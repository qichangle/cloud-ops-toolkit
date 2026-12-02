"""Read-only payload run over the pinned A1 SSH connection, with stdin as code."""

import json
import sqlite3
import sys
from contextlib import closing

sys.path.insert(0, "/usr/local/lib/cloudops-oci-worker")
import oci_lifecycle as lifecycle


def probe(job_id):
    config, compartment, subnet, images = lifecycle.local_scope()
    oci = lifecycle.oci
    options = lifecycle.provider._client_options(oci)
    compute = oci.core.ComputeClient(config, **options)
    if not job_id:
        response, state = lifecycle.list_all(compute.list_instances, compartment)
        count = None
        if response is not None and all(row.compartment_id == compartment for row in response.data):
            count = sum(row.lifecycle_state != "TERMINATED" for row in response.data)
        with closing(sqlite3.connect(lifecycle.DB.as_uri() + "?mode=ro", uri=True)) as db:
            ids = db.execute("SELECT id FROM jobs WHERE kind='launch-confirm' "
                             "AND json_extract(payload,'$.provider')='oci'").fetchall()
        eligible = 0
        for (key,) in ids:
            try:
                lifecycle.load_job(lifecycle.DB, key)
            except (lifecycle.EvidenceError, ValueError):
                continue
            eligible += 1
        return {"status": "scope_read" if count is not None else state, "visibleVms": count,
                "eligibleJobs": eligible}
    job = lifecycle.load_job(lifecycle.DB, job_id)
    network = oci.core.VirtualNetworkClient(config, **options)
    result = lifecycle.reconcile(compute, network, job, compartment, images, subnet=subnet)
    if result["status"] != "matched":
        return {"status": result["status"]}
    item, read_status = lifecycle.read(compute.get_instance, result["instanceId"])
    if (item is None or item.data.id != result["instanceId"]
            or item.headers.get("etag") != result.get("etag") or not result.get("etag")):
        return {"status": "instance_login_binding_" + (read_status if item is None else "changed")}
    registered = (lifecycle.ROOT / "instance-ssh.pub").read_text(encoding="ascii").split()[:2]
    published = (item.data.metadata or {}).get("ssh_authorized_keys", "").strip().splitlines()
    if not registered or len(published) != 1 or published[0].split()[:2] != registered:
        return {"status": "registered_launch_key_not_verified"}
    return {**{key: result[key] for key in ("status", "jobId", "instanceId", "region", "state", "vnics")},
            "loginKey": " ".join(registered)}


try:
    print(json.dumps(probe(sys.argv[1] if len(sys.argv) == 2 else None), ensure_ascii=True))
except lifecycle.EvidenceError as error:
    print(json.dumps({"status": str(error)}))
except Exception:
    print('{"status":"scope_read_failed"}')
