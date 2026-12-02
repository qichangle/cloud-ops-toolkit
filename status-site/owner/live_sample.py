"""Return the fixed, read-only response for an enrolled SSH probe."""
import json
from pathlib import Path
import sys
from host_sample import sample_host
from traffic_sample import sample
from network_view import external_check, read_json

if __name__ == "__main__":
    data = {"sample": sample_host(), "trafficSample": sample()}
    if sys.argv[1:] != ["--host-only"]:
        data.update(offsite=external_check(),
                    ssCounter=read_json(Path("/var/lib/cloudops-probe/ss-counter.json")))
    print(json.dumps(data, allow_nan=False))
