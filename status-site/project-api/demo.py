"""Run the real project queue with simulated Colab receipts and a temporary database."""

from io import BytesIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

import server

sys.path.insert(1, str(Path(__file__).resolve().parents[1] / "owner"))
import api
import jobs


def request(operation, *, write=False, project="example-project", **arguments):
    frame = {"version": "v1", "operation": operation, "arguments": arguments}
    return server.response(api, BytesIO(json.dumps(frame).encode() + b"\n"), project,
                           set(api.MUTATIONS) if write else set())


def finish(job_id, **details):
    lease = jobs.poll()
    if lease["job"] is None or lease["job"]["id"] != job_id:
        raise RuntimeError("Unexpected demo job lease")
    result = jobs.worker_request({"action": "finish", "id": job_id, "lease": lease["lease"],
                                  "ok": True, "summary": "Simulated receipt", "retryable": False, **details})
    if not result["ok"]:
        raise RuntimeError("Simulated receipt was rejected")


def configure(directory):
    jobs.DB = directory / "jobs.db"
    jobs.QUEUE_PAUSE = directory / "paused"
    jobs.CLOUD_PATHS = {name: (directory / f"enable-{name}", directory / f"{name}.sock")
                        for name in jobs.CLOUD_PATHS}
    jobs.initialize()
    api.initialize()


def run(directory):
    configure(directory)
    preview = str(uuid4())
    denied = request("preview", provider="colab", requestId=preview)["status"]
    queued = request("preview", write=True, provider="colab", requestId=preview)["job"]["status"]
    finish(preview, plans=[{"id": "t4", "label": "Example T4", "status": "ready", "reason": "",
                            "detail": "Synthetic capacity", "cost": "Sample only"}])
    launch = str(uuid4())
    apply = dict(requestId=launch, previewId=preview, planId="t4", confirmed=True)
    request("apply", write=True, **apply)["job"]
    duplicate = request("apply", write=True, **apply)["job"]["id"] == launch
    finish(launch)
    handoff = request("handoff", launchId=launch)
    api.verify_use("example-project", launch, None, handoff["expectedIdentity"]["sessionName"])
    hidden = request("job", project="another-project", id=launch)["status"]
    release = str(uuid4())
    request("release", write=True, requestId=release, launchId=launch, confirmed=True)["job"]
    finish(release)
    state = request("handoff", launchId=launch)["release"]["state"]
    if (denied, queued, duplicate, hidden, state) != (403, "queued", True, 404, "released_at_readback"):
        raise RuntimeError("Unexpected results in simulated lifecycle")
    return {"mode": "simulation", "providers_in_catalog": sorted(request("catalog")["providers"]),
            "read_only_preview_http_status": denied, "preview_initial_status": queued,
            "repeat_confirmation_reuses_job": duplicate, "other_project_http_status": hidden,
            "simulated_release": state}


if __name__ == "__main__":
    with TemporaryDirectory(prefix="cloudops-demo-") as temp:
        print(json.dumps(run(Path(temp)), indent=2))
