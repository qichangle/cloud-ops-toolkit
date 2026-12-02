"""Process OCI previews and confirmed launches over the local owner job socket."""
from configparser import ConfigParser
from datetime import datetime
import json
import logging
import os
from pathlib import Path
import socket
import sys
import time
from uuid import UUID

import oci
import oci_provision as provider

if __package__:
    from . import oci_lifecycle as lifecycle, oci_release
else:
    import oci_lifecycle as lifecycle
    import oci_release


SOCKET = "/run/cloudops-oci-jobs.sock"
LIMIT = 48 * 1024
LOG = logging.getLogger("cloudops-oci")


def scope():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    parser = ConfigParser(interpolation=None)
    with (credentials / "config").open(encoding="utf-8") as stream:
        parser.read_file(stream)
    profile = parser["CLOUDOPS_PHOENIX_PROVISION"]
    # The source key can only be read by root. Bind signing to the systemd copy
    # before handing the config to the SDK, which checks the key path on load.
    config = {field: profile[field] for field in ("user", "fingerprint", "tenancy", "region")}
    config["key_file"] = str(credentials / "api-signing")
    oci.config.validate_config(config)
    if config["region"] != provider.REGION:
        raise ValueError("Invalid OCI region")
    binding = json.loads((credentials / "scope").read_text(encoding="utf-8"))
    compartment = provider._ocid(binding["compartment_id"], "compartment")
    subnet = provider._ocid(binding["subnet_id"], "subnet")
    bound_ids = binding["images"].keys()
    if not provider.LEGACY_IDS <= bound_ids <= provider._PLANS.keys():
        raise ValueError("Invalid OCI image coverage")
    images = {plan: provider._ocid(image, "image") for plan, image in binding["images"].items()}
    legacy_images = {provider._PLANS[plan].architecture: images[plan] for plan in provider.LEGACY_IDS}
    if any(image != legacy_images[provider._PLANS[plan].architecture] for plan, image in images.items()):
        raise ValueError("OCI preset image extends the approved architecture binding")
    access = provider._public_key((credentials / "instance-ssh").read_text(encoding="utf-8").strip())
    return config, compartment, subnet, images, access


def exchange(event):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect(SOCKET)
        client.sendall(json.dumps(event, ensure_ascii=True).encode("ascii") + b"\n")
        with client.makefile("rb") as stream:
            data = stream.readline(LIMIT + 1)
    if len(data) > LIMIT or not data.endswith(b"\n"):
        raise ValueError("Incomplete OCI queue response")
    response = json.loads(data)
    if not isinstance(response, dict):
        raise ValueError("Invalid OCI queue response")
    return response


def valid_id(value):
    if not isinstance(value, str):
        return False
    try:
        parsed = UUID(value)
    except ValueError:
        return False
    return bool(parsed.int and str(parsed) == value)


def release_modes():
    path = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "scope"
    configured = json.loads(path.read_text(encoding="utf-8")).get("release_modes", [])
    if (not isinstance(configured, list)
            or any(not isinstance(mode, str) or mode not in oci_release.MODES for mode in configured)):
        raise ValueError("Invalid OCI release modes")
    return frozenset(configured)


def execute(job, writer, modes=frozenset(), lease_deadline=0):
    if job.get("provider") != "oci" or not valid_id(job.get("id")):
        return {"ok": False, "summary": "OCI 作业目标无效"}
    if job["kind"] in {"release-preview", "launch-stop"}:
        try:
            return oci_release.execute(job, writer, modes, lease_deadline)
        except lifecycle.EvidenceError as error:
            return oci_release.blocked(error)
    plan_id = job.get("planId")
    if job["kind"] == "launch-preview":
        if plan_id is not None and (not isinstance(plan_id, str) or plan_id not in provider._PLANS):
            return {"ok": False, "summary": "OCI 预检预设无效"}
        plans = provider._sdk_options(oci, writer[0], writer=writer, plan_id=plan_id)
        return {"ok": True, "summary": "凤凰城执行器已核对申请配置", "plans": plans}
    plan = job.get("plan")
    if (job["kind"] != "launch-confirm" or job.get("confirmed") is not True
            or not valid_id(job.get("previewId")) or not isinstance(plan, dict)
            or plan.get("status") != "ready" or plan.get("id") != plan_id
            or not isinstance(plan_id, str) or plan_id not in provider._PLANS):
        return {"ok": False, "summary": "OCI 申请缺少有效确认"}
    if not modes:
        return provider._sdk_launch(oci, writer[0], plan, job["id"], writer=writer)

    def capture(compute, instance, image_id):
        block = oci.core.BlockstorageClient(writer[0], **provider._client_options(oci))
        deadline = min(time.time() + 70, lease_deadline - 15)
        return oci_release.capture_launch(compute, instance, image_id, block, deadline)

    return provider._sdk_launch(oci, writer[0], plan, job["id"], writer=writer, capture=capture)


def save_report(path, report):
    stage = path.with_suffix(".next")
    with stage.open("w", encoding="ascii") as handle:
        json.dump(report, handle, ensure_ascii=True)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(stage, path)


def cycle(writer, pending, modes):
    if pending.exists():
        report = json.loads(pending.read_text(encoding="ascii"))
        ack = exchange(report)
        if ack.get("ok") is True or ack.get("error") == "lease_closed":
            pending.unlink()
        else:
            LOG.error("OCI queue rejected a result")
        return
    claim = exchange({"action": "poll"})
    if claim.get("ok") is not True:
        raise ValueError("OCI queue could not be reached")
    job = claim.get("job")
    if job is None:
        return
    if (not isinstance(job, dict) or job.get("status") != "running"
            or job.get("kind") not in {"launch-preview", "launch-confirm", "release-preview", "launch-stop"}
            or not valid_id(job.get("id")) or not isinstance(claim.get("lease"), str)):
        raise ValueError("Invalid OCI lease response")
    lease_deadline = datetime.fromisoformat(claim["leaseUntil"]).timestamp()
    if lease_deadline - time.time() < 100:
        return
    try:
        if datetime.fromisoformat(job["expiresAt"]).timestamp() <= time.time():
            result = {"ok": False, "summary": "OCI 作业已过期"}
        else:
            result = execute(job, writer, modes, lease_deadline)
    except Exception:
        if job["kind"] in {"release-preview", "launch-stop"}:
            result = oci_release.blocked(lifecycle.EvidenceError("verify_required"))
        else:
            result = {"ok": False, "summary": "OCI 查询未完成" if job["kind"] == "launch-preview" else provider.UNKNOWN}
    report = {"action": "finish", "id": job["id"], "lease": claim["lease"], "retryable": False, **result}
    save_report(pending, report)


def main():
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    writer = scope()
    modes = release_modes()
    if sys.argv[1:] == ["--check"]:
        oci.core.ComputeClient(writer[0], **provider._client_options(oci))
        print("OCI sandbox credentials validated.")
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--preview":
        print(json.dumps(provider._sdk_options(oci, writer[0], writer=writer, plan_id=sys.argv[2]),
                         ensure_ascii=True, allow_nan=False))
        return
    if sys.argv[1:]:
        raise ValueError("Invalid OCI worker operation")
    pending = Path(os.environ["STATE_DIRECTORY"]) / "pending.json"
    while True:
        try:
            cycle(writer, pending, modes)
        except (OSError, ValueError):
            LOG.warning("OCI queue exchange did not finish")
        time.sleep(0.25 if pending.exists() else 2)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("OCI worker configuration did not pass validation") from None
