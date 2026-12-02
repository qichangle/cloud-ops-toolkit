"""Operator-only reconciliation for owner-panel OCI launch jobs."""

import argparse
from configparser import ConfigParser
from contextlib import closing
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import UUID

import oci
import oci_provision as provider

ROOT = Path("/etc/cloudops-oci-provision")
DB = Path("/var/lib/cloudops-device/jobs.db")
PROFILE = "CLOUDOPS_PHOENIX_PROVISION"
UNKNOWN_SUMMARIES = {
    provider.UNKNOWN,
    "确认已过期，上次操作结果未确认，请在云控制台核对",
    "工作端未上报结果，请核对实际状态",
}
RECLAIM_STATES = {"RUNNING", "STOPPED"}


class EvidenceError(Exception):
    """The available evidence cannot authorize a lifecycle operation."""


def canonical_job(value):
    parsed = UUID(value)
    if not parsed.int or str(parsed) != value:
        raise ValueError("Require canonical job UUID")
    return parsed


def load_job(db_path, job_id):
    parsed = canonical_job(job_id)
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if row is None or row["kind"] != "launch-confirm" or row["attempts"] < 1:
        raise EvidenceError("no_eligible_launch_job")
    payload, result = json.loads(row["payload"]), json.loads(row["result"] or "{}")
    plan = payload.get("plan")
    plan_id = payload.get("planId")
    if (payload.get("provider") != "oci" or not isinstance(plan, dict)
            or not isinstance(plan_id, str) or plan_id not in provider._PLANS
            or plan.get("id") != plan_id or plan.get("status") != "ready"
            or payload.get("previewId") != row["preview_id"] or not row["preview_id"]):
        raise EvidenceError("job_binding_mismatch")
    canonical_job(row["preview_id"])
    if row["status"] == "succeeded" and result.get("ok") is True:
        outcome = "accepted"
    elif row["status"] in {"failed", "expired"} and result.get("summary") in UNKNOWN_SUMMARIES:
        outcome = "unconfirmed"
    else:
        raise EvidenceError("job_outcome_not_eligible")
    return {"id": job_id, "outcome": outcome, "plan": plan_id, "name": f"owner-vm-{parsed.hex}",
            "created": row["created"], "updated": row["updated"]}


def local_scope():
    parser = ConfigParser(interpolation=None)
    with (ROOT / "config").open(encoding="utf-8") as stream:
        parser.read_file(stream)
    section = parser[PROFILE]
    config = {name: section[name] for name in ("user", "fingerprint", "tenancy", "region")}
    config["key_file"] = str(ROOT / "api-signing.pem")
    oci.config.validate_config(config)
    if config["region"] != provider.REGION:
        raise EvidenceError("region_mismatch")
    binding = json.loads((ROOT / "scope.json").read_text(encoding="utf-8"))
    return (config, provider._ocid(binding["compartment_id"], "compartment"),
            provider._ocid(binding["subnet_id"], "subnet"), binding["images"])


def read(operation, *args, **kwargs):
    try:
        return operation(*args, **kwargs), "ok"
    except oci.exceptions.ServiceError as error:
        return None, "denied_or_missing" if error.status in (401, 403, 404) else "unconfirmed"
    except (oci.exceptions.RequestException, OSError):
        return None, "unconfirmed"


def list_all(operation, *args, **kwargs):
    return read(oci.pagination.list_call_get_all_results, operation, *args, **kwargs)


def instance_matches(item, job, compartment, image_id):
    spec = provider._PLANS[job["plan"]]
    tags = item.freeform_tags or {}
    shape = item.shape_config
    source_image = getattr(getattr(item, "source_details", None), "image_id", None)
    return (bool(item.id) and item.compartment_id == compartment and item.display_name == job["name"]
            and tags.get("owner-job") == job["id"] and tags.get("owner-plan") == job["plan"]
            and (item.availability_domain or "").rsplit(":", 1)[-1] == spec.domain
            and item.shape == spec.shape and (source_image or item.image_id) == image_id
            and item.image_id in (None, image_id)
            and (not spec.flex or shape is not None and (shape.ocpus, shape.memory_in_gbs) == spec.flex))


def attached(operation, *args, instance, id_field, **kwargs):
    response, status = list_all(operation, *args, instance_id=instance.id, **kwargs)
    if response is None:
        return {"status": status, "items": []}
    active = [row for row in response.data if row.lifecycle_state != "DETACHED"]
    if any(row.instance_id != instance.id or not getattr(row, id_field, None) for row in active):
        return {"status": "binding_mismatch", "items": []}
    items = [{"id": getattr(row, id_field), "attachmentId": row.id, "state": row.lifecycle_state}
             for row in active]
    if len({item["id"] for item in items}) != len(items):
        return {"status": "ambiguous", "items": []}
    return {"status": "ok", "items": sorted(items, key=lambda item: item["id"])}


def reconcile(compute, network, job, compartment, images, *, block=None, subnet=None):
    evidence = {"jobId": job["id"], "jobOutcome": job["outcome"], "planId": job["plan"],
                "region": provider.REGION, "compartmentId": compartment}
    image_id = images.get(job["plan"])
    if not image_id:
        return dict(evidence, status="plan_binding_missing")
    response, status = list_all(compute.list_instances, compartment)
    if response is None:
        return dict(evidence, status=status)
    candidates = [row for row in response.data if row.display_name == job["name"]
                  or (row.freeform_tags or {}).get("owner-job") == job["id"]]
    if len(candidates) != 1:
        return dict(evidence, status="not_observed" if not candidates else "ambiguous")
    candidate = candidates[0]
    if not instance_matches(candidate, job, compartment, image_id):
        return dict(evidence, status="binding_mismatch")
    response, status = read(compute.get_instance, candidate.id)
    if response is None:
        return dict(evidence, status=status)
    item = response.data
    etag = response.headers.get("etag")
    if item.id != candidate.id or not instance_matches(item, job, compartment, image_id):
        return dict(evidence, status="binding_mismatch")
    boot = attached(compute.list_boot_volume_attachments, item.availability_domain, compartment,
                    instance=item, id_field="boot_volume_id")
    if boot["status"] == "ok" and len(boot["items"]) > 1:
        boot = {"status": "ambiguous", "items": []}
    data = attached(compute.list_volume_attachments, compartment, instance=item, id_field="volume_id")
    if block is not None:
        for group, operation in ((boot, block.get_boot_volume), (data, block.get_volume)):
            for volume in group["items"]:
                disk, volume_status = read(operation, volume["id"])
                volume["lookupStatus"] = volume_status
                if disk is not None:
                    if disk.data.id != volume["id"] or disk.data.compartment_id != compartment:
                        volume["lookupStatus"] = "binding_mismatch"
                    else:
                        volume.update(volumeState=disk.data.lifecycle_state, sizeGb=disk.data.size_in_gbs)
    vnics = attached(compute.list_vnic_attachments, compartment, instance=item, id_field="vnic_id")
    for vnic in vnics["items"]:
        response, status = read(network.get_vnic, vnic["id"])
        vnic["connectionStatus"] = status
        if response is not None:
            nic = response.data
            if nic.id != vnic["id"] or subnet is not None and nic.subnet_id != subnet:
                vnic["connectionStatus"] = "binding_mismatch"
            else:
                vnic.update(primary=nic.is_primary, privateIp=nic.private_ip, publicIp=nic.public_ip)
    return dict(evidence, status="matched", instanceId=item.id, state=item.lifecycle_state,
                availabilityDomain=item.availability_domain.rsplit(":", 1)[-1], shape=item.shape, etag=etag,
                bootVolumes=boot, dataVolumes=data, vnics=vnics)


def prepare(evidence, instance_id, now):
    if (evidence["status"] != "matched" or evidence["instanceId"] != instance_id
            or evidence["state"] not in RECLAIM_STATES or not evidence["etag"]
            or evidence["dataVolumes"]["status"] != "ok" or evidence["dataVolumes"]["items"]
            or evidence["vnics"]["status"] != "ok" or len(evidence["vnics"]["items"]) != 1
            or evidence["bootVolumes"]["status"] != "ok" or len(evidence["bootVolumes"]["items"]) != 1):
        raise EvidenceError("insufficient_reclaim_evidence")
    vnic = evidence["vnics"]["items"][0]
    if vnic.get("connectionStatus") != "ok" or vnic.get("primary") is not True or vnic.get("publicIp"):
        raise EvidenceError("primary_private_vnic_not_confirmed")
    for group in ("bootVolumes", "dataVolumes", "vnics"):
        if any(item["state"] != "ATTACHED" or item.get("lookupStatus", "ok") != "ok"
               for item in evidence[group]["items"]):
            raise EvidenceError("attachment_binding_not_stable")
    # Independent attachments can change outside the instance ETag. Keep all volumes.
    manifest = {key: evidence[key] for key in (
        "jobId", "jobOutcome", "planId", "compartmentId", "instanceId", "state", "etag", "availabilityDomain",
        "bootVolumes", "dataVolumes", "vnics")}
    expiry = int(now) + 300
    return f"{expiry}.{challenge(manifest, expiry)}", manifest


def challenge(manifest, expiry):
    payload = json.dumps([expiry, manifest, True, True], sort_keys=True, separators=(",", ":"))
    return sha256(payload.encode()).hexdigest()


def reclaim(compute, evidence, instance_id, token, now):
    _, manifest = prepare(evidence, instance_id, now)
    timestamp, signature = token.split(".", maxsplit=1)
    expiry = int(timestamp)
    if not 0 < expiry - now <= 300 or not compare_digest(signature, challenge(manifest, expiry)):
        raise EvidenceError("confirmation_expired_or_binding_changed")
    try:
        response = compute.terminate_instance(
            instance_id, if_match=evidence["etag"], preserve_boot_volume=True,
            preserve_data_volumes_created_at_launch=True, retry_strategy=oci.retry.NoneRetryStrategy(),
        )
    except oci.exceptions.ServiceError as error:
        if error.status in (401, 403, 404):
            return {"status": "denied_or_missing"}
        if error.status in (409, 412):
            return {"status": "state_changed"}
        return {"status": "unconfirmed_do_not_retry"}
    except (oci.exceptions.RequestException, OSError):
        return {"status": "unconfirmed_do_not_retry"}
    return {"status": "termination_accepted" if response.status in (200, 202, 204) else "unconfirmed_do_not_retry"}


def write_handoff(path, evidence):
    if not path.is_absolute() or path.parent.stat().st_mode & 0o077 or path.parent.stat().st_uid != os.geteuid():
        raise EvidenceError("handoff_requires_operator_private_directory")
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as stream:
        json.dump({key: value for key, value in evidence.items() if key != "etag"}, stream, indent=2)
        stream.write("\n")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job_uuid")
    parser.add_argument("--handoff", type=Path)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--prepare", metavar="INSTANCE_OCID")
    actions.add_argument("--reclaim", metavar="INSTANCE_OCID")
    parser.add_argument("--confirm", metavar="PREPARATION_TOKEN")
    args = parser.parse_args()
    if bool(args.confirm) != bool(args.reclaim) or (args.handoff and args.reclaim):
        parser.error("--reclaim requires --confirm and cannot be combined with --handoff")
    job = load_job(DB, args.job_uuid)
    config, compartment, subnet, images = local_scope()
    compute = oci.core.ComputeClient(config, **provider._client_options(oci))
    network = oci.core.VirtualNetworkClient(config, **provider._client_options(oci))
    block = oci.core.BlockstorageClient(config, **provider._client_options(oci))
    evidence = reconcile(compute, network, job, compartment, images, block=block, subnet=subnet)
    if args.handoff:
        write_handoff(args.handoff, evidence)
    result = {key: evidence[key] for key in ("jobId", "jobOutcome", "planId", "status", "state") if key in evidence}
    for key in ("bootVolumes", "dataVolumes", "vnics"):
        if key in evidence:
            result[key] = {"status": evidence[key]["status"], "observed": len(evidence[key]["items"])}
    if args.prepare:
        token, _ = prepare(evidence, provider._ocid(args.prepare, "instance"), time.time())
        result.update(confirmation=token, expiresInSeconds=300, preserveVolumes=True)
    if args.reclaim:
        result = reclaim(compute, evidence, provider._ocid(args.reclaim, "instance"), args.confirm, time.time())
    print(json.dumps(result, ensure_ascii=True))
    return 0 if result["status"] in {"matched", "termination_accepted"} else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except EvidenceError as error:
        sys.exit(str(error))
    except Exception:
        sys.exit("lifecycle_check_failed")
