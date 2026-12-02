"""Exercise publication against real catalog shapes without making API calls."""

from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

from catalog_maintain import PROVIDERS, publish, read_json, write_json


def main(gcp_seed, oci_seed):
    seeds = {key: read_json(Path(path)) for key, path in zip(PROVIDERS, (gcp_seed, oci_seed))}
    with TemporaryDirectory() as folder:
        state = Path(folder)
        output = state / "combined.json"
        for key, data in seeds.items():
            write_json(state / f"{key}-seed.json", data)

        unavailable = dict.fromkeys(PROVIDERS)
        retained = publish(state, output, None, unavailable)
        for key in PROVIDERS:
            assert retained[key][0] == "stale"
            assert retained[key][1] == seeds[key]["queriedAt"]

        gcp = deepcopy(seeds["gcp"])
        oci = deepcopy(seeds["oci"])
        now = datetime.now(timezone.utc)
        gcp["queriedAt"] = oci["queriedAt"] = now.isoformat()
        assert publish(state, output, None, {"gcp": gcp, "oci": oci})["oci"][0] == "ok"

        gcp["rows"].pop()
        oci["shapes"].pop()
        last_domain = next(reversed(oci["domains"]))
        oci["domains"][last_domain]["shapeCount"] -= 1
        oci["queriedAt"] = gcp["queriedAt"] = (now - timedelta(seconds=1)).isoformat()
        rejected = publish(state, output, None, {"gcp": gcp, "oci": oci})
        assert all(rejected[key] == ("stale", now.isoformat(), retained[key][2]) for key in PROVIDERS)

        gcp["queriedAt"] = oci["queriedAt"] = datetime.now(timezone.utc).isoformat()
        rejected = publish(state, output, None, {"gcp": gcp, "oci": oci})
        assert all(rejected[key] == ("stale", now.isoformat(), retained[key][2]) for key in PROVIDERS)

        gcp["status"] = "partial"
        oci["status"] = "partial"
        assert publish(state, output, None, {"gcp": gcp, "oci": oci}) == rejected

        unpriced = deepcopy(seeds["gcp"])
        next(row for row in unpriced["rows"] if row["computeUsdPerHour"] is not None)["computeUsdPerHour"] = None
        unpriced["queriedAt"] = datetime.now(timezone.utc).isoformat()
        assert publish(state, output, None, {"gcp": unpriced, "oci": None}) == rejected

        new_seed = deepcopy(seeds["gcp"])
        new_seed["queriedAt"] = datetime.now(timezone.utc).isoformat()
        write_json(state / "gcp-seed.json", new_seed)
        promoted = publish(state, output, None, unavailable)
        assert promoted["gcp"] == ("stale", new_seed["queriedAt"], retained["gcp"][2])
        assert promoted["oci"] == rejected["oci"]

    print("Verified missing credentials, complete refresh, rollback rejection, reduced coverage and partial responses.")


if __name__ == "__main__":
    main(*sys.argv[1:])
