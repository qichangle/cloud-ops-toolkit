"""Read cloud catalogs with dedicated identities and publish last-good coverage."""

import argparse
from collections import Counter
from configparser import ConfigParser
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
from tempfile import NamedTemporaryFile, TemporaryDirectory

from gcp_plans import E2_ZONES, REGIONS


PROVIDERS = ("gcp", "oci")
AD_NAMES = frozenset(f"PHX-AD-{n}" for n in (1, 2, 3))
STATE = Path("/var/lib/cloudops-compute-catalog")
OUTPUT = Path("/srv/cloudops-owner/compute-catalog.json")
ATTEMPT_AGE = timedelta(minutes=10)
JSON_LIMIT = 8 * 1024 * 1024


def write_json(path, data, group=None):
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8") as stream:
        temporary = Path(stream.name)
        try:
            json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            stream.close()
            if group is not None:
                os.chown(temporary, 0, group)
                temporary.chmod(0o640)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def read_json(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if stat.S_ISREG(info.st_mode) and 0 < info.st_size <= JSON_LIMIT:
                return json.loads(stream.read(JSON_LIMIT + 1))
    except (OSError, ValueError):
        pass
    return None


def coverage(provider, data):
    if not isinstance(data, dict) or data.get("status") != "ok":
        raise ValueError("Incomplete provider snapshot")
    if provider == "gcp":
        from gcp_catalog import SOURCE

        regions = data["regions"]
        if set(regions) != set(REGIONS) or data["source"] != SOURCE:
            raise ValueError("Unexpected Google regions or catalog source")
        locations = {}
        for region, zones in regions.items():
            for zone in zones:
                if zone in locations or not re.fullmatch(re.escape(region) + r"-[a-z]", zone):
                    raise ValueError("Invalid Google zone")
                locations[zone] = region
        if not set(E2_ZONES) <= locations.keys():
            raise ValueError("Google zones missing")
        ids = [(row["zone"], row["id"]) for row in data["rows"]
               if row["provider"] == "gcp" and row["region"] == locations[row["zone"]]
               and row["id"] == f'gcp-{row["name"]}-{row["zone"]}']
        expected = set(locations)
        size = len(data["rows"])
    else:
        from oci_shapes import REGION, SHAPES_SOURCE

        locations = data["domains"]
        if (data["region"] != REGION or data["source"] != SHAPES_SOURCE
                or data["scope"] != "tenancy_shape_listing" or locations.keys() != AD_NAMES):
            raise ValueError("Unexpected Oracle region or catalog scope")
        ids = [(row["availabilityDomain"], row["shape"]) for row in data["shapes"]]
        expected = AD_NAMES
        size = len(data["shapes"])
    counts = Counter(zone for zone, _ in ids)
    if (len(ids) != size or len(set(ids)) != size or counts.keys() != expected
            or any(not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,127}", name) for _, name in ids)):
        raise ValueError("Catalog rows are inconsistent")
    if provider == "oci" and any(detail["status"] != "ok" or detail["shapeCount"] != counts[zone]
                                 for zone, detail in locations.items()):
        raise ValueError("Oracle response omitted shapes")
    return counts


def stamp(data):
    value = datetime.fromisoformat(data["queriedAt"])
    if value.utcoffset() is None:
        raise ValueError("Catalog timestamp has no timezone")
    return value


def price_coverage(data, field):
    return Counter(row["zone"] for row in data["rows"] if row.get(field) is not None)


def complete_update(provider, previous, candidate):
    minimum = coverage(provider, previous)
    incoming = coverage(provider, candidate)
    if stamp(candidate) < stamp(previous) or any(incoming[zone] < count for zone, count in minimum.items()):
        return False
    if provider == "gcp":
        for field, date in (("computeUsdPerHour", "checkedAt"), ("instanceUsdPerHour", "instanceCheckedAt")):
            old_prices = price_coverage(previous, field)
            new_prices = price_coverage(candidate, field)
            old_date = (previous.get("pricing") or {}).get(date, "")
            new_date = (candidate.get("pricing") or {}).get(date, "")
            if new_date < old_date or any(new_prices[zone] < count for zone, count in old_prices.items()):
                return False
    return True


def select(provider, state, candidate, now):
    baseline = state / f"{provider}.json"
    seed = read_json(state / f"{provider}-seed.json")
    previous = read_json(baseline) or seed
    if (seed is not None and stamp(seed) > stamp(previous)
            and complete_update(provider, previous, seed) and stamp(seed) <= now):
        previous = seed
    coverage(provider, previous)
    if candidate is not None:
        try:
            since = now - stamp(candidate)
            if timedelta(0) <= since <= ATTEMPT_AGE and complete_update(provider, previous, candidate):
                return candidate, "ok"
        except (KeyError, ValueError, TypeError, AttributeError):
            pass
    return previous, "stale"


def provider_read(provider):
    if provider == "gcp":
        import google_auth
        from gcp_catalog import collect_catalog

        project = google_auth.configured_project()
        with google_auth.session(project) as session:
            return collect_catalog(session, project)

    import oci
    from oci_provision import _sdk_catalog
    from oci_shapes import REGION

    directory = Path(os.environ["CREDENTIALS_DIRECTORY"])
    parser = ConfigParser(interpolation=None)
    with (directory / "config").open(encoding="utf-8") as stream:
        parser.read_file(stream)
    source = parser["CLOUDOPS_PHOENIX_PROVISION"]
    config = {field: source[field] for field in ("user", "fingerprint", "tenancy", "region")}
    config["key_file"] = str(directory / "api-signing")
    if config["region"] != REGION:
        raise ValueError("Unexpected Oracle region")
    oci.config.validate_config(config)
    return _sdk_catalog(oci, config)


def candidate_path(provider):
    return Path(f"/var/lib/cloudops-catalog-{provider}/candidate.json")


def refresh(provider):
    path = candidate_path(provider)
    path.unlink(missing_ok=True)
    try:
        snapshot = provider_read(provider)
        if snapshot["status"] != "ok":
            statuses = Counter(detail["status"] for detail in snapshot.get("domains", {}).values())
            print(f"{provider}: live read {snapshot['status']}; domain results {dict(statuses)}")
            return
        counts = coverage(provider, snapshot)
    except Exception as error:
        print(f"{provider}: no usable live catalog ({type(error).__name__})")
        return
    write_json(path, snapshot)
    print(f"{provider}: {sum(counts.values())} live rows")


def read_attempt(provider):
    try:
        result = subprocess.run(
            ["systemctl", "show", "--property=Result", "--value", f"cloudops-catalog-refresh@{provider}.service"],
            check=False, capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode == 0 and result.stdout.strip() == "success":
        return read_json(candidate_path(provider))
    return None


def publish(state, output, group, attempts):
    from compute_catalog import build

    now = datetime.now(timezone.utc)
    selected = {provider: select(provider, state, attempts[provider], now) for provider in PROVIDERS}
    with TemporaryDirectory(dir=state) as stage:
        gcp_path = Path(stage) / "gcp.json"
        write_json(gcp_path, selected["gcp"][0])
        result = build(gcp_path, selected["oci"][0])
    for provider, (raw, status) in selected.items():
        result["providers"][provider]["status"] = status
        if provider == "gcp" and raw.get("pricing"):
            result["providers"][provider]["pricing"] = raw["pricing"]
        baseline = state / f"{provider}.json"
        if status == "ok" or not baseline.exists() or stamp(raw) > stamp(read_json(baseline)):
            write_json(baseline, raw)
    write_json(output, result, group)
    return {key: (value["status"], value["asOf"], len(value["rows"]))
            for key, value in result["providers"].items()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=(*PROVIDERS, "publish"))
    args = parser.parse_args()
    if args.operation == "publish":
        import grp

        attempts = {provider: read_attempt(provider) for provider in PROVIDERS}
        print(publish(STATE, OUTPUT, grp.getgrnam("caddy").gr_gid, attempts))
    else:
        refresh(args.operation)


if __name__ == "__main__":
    main()
