"""Owner queue lifecycle operations for launch-bound OCI instances and boot volumes."""

from hashlib import sha256
from hmac import compare_digest
import json
import time
from uuid import UUID

import oci
import oci_provision as provider

if __package__:
    from . import oci_lifecycle as lifecycle
else:
    import oci_lifecycle as lifecycle


MODES = {"retain-boot", "delete-boot"}
PREVIEW_SECONDS = 180
UNKNOWN = "UNCONFIRMED"


def boot_attachments(compute, domain, compartment, **filters):
    response, status = lifecycle.list_all(compute.list_boot_volume_attachments, domain, compartment, **filters)
    require_read(response, status)
    return response.data


def require_read(response, status):
    if response is None:
        raise lifecycle.EvidenceError("permission" if status == "denied_or_missing" else "verify_required")


def disk_matches(disk, disk_id, compartment, domain, image_id):
    return (disk.id == disk_id and disk.compartment_id == compartment and disk.availability_domain == domain
            and disk.image_id == image_id and disk.size_in_gbs == provider.BOOT_GB
            and disk.source_details is None)


def capture_launch(compute, instance, image_id, block, deadline):
    """Capture the original attachment only during the successful LaunchInstance call."""
    provider._ocid(instance.id, "instance")
    while time.time() + 24 < deadline:
        attachments = boot_attachments(compute, instance.availability_domain, instance.compartment_id,
                                       instance_id=instance.id)
        if len(attachments) > 1:
            return None
        if attachments:
            row = attachments[0]
            disk_id = provider._ocid(row.boot_volume_id, "bootvolume")
            if (row.instance_id != instance.id or row.compartment_id != instance.compartment_id
                    or row.availability_domain != instance.availability_domain):
                return None
            if row.lifecycle_state == "ATTACHED":
                disk, status = lifecycle.read(block.get_boot_volume, disk_id)
                require_read(disk, status)
                if (disk_matches(disk.data, disk_id, instance.compartment_id, instance.availability_domain, image_id)
                        and disk.data.time_created and instance.time_created and row.time_created
                        and abs((disk.data.time_created - instance.time_created).total_seconds()) <= 120
                        and abs((row.time_created - instance.time_created).total_seconds()) <= 120
                        and disk.data.lifecycle_state in {"PROVISIONING", "AVAILABLE"}):
                    return {"instanceId": instance.id, "bootVolumeId": disk_id,
                            "bootAttachmentId": provider._ocid(row.id, "bootvolumeattachment"),
                            "availabilityDomain": instance.availability_domain,
                            "compartmentId": instance.compartment_id, "imageId": image_id}
                return None
            if row.lifecycle_state != "ATTACHING":
                return None
        time.sleep(2)
    return None


def bound_target(job, writer):
    _, compartment, _, images, _ = writer
    receipt = job.get("ociLaunchReceipt")
    launch = lifecycle.canonical_job(job["launchId"])
    plan = job["planId"]
    mode = job.get("releaseMode")
    if (mode not in MODES or not isinstance(receipt, dict) or receipt.get("compartmentId") != compartment
            or not images.get(plan) or receipt.get("imageId") != images[plan]
            or receipt["availabilityDomain"].rsplit(":", 1)[-1] != provider._PLANS[plan].domain):
        raise lifecycle.EvidenceError("no_evidence")
    for field, kind in (("instanceId", "instance"), ("bootVolumeId", "bootvolume"),
                        ("bootAttachmentId", "bootvolumeattachment")):
        provider._ocid(receipt[field], kind)
    proof = {"id": str(launch), "name": f"owner-vm-{launch.hex}", "plan": plan, "outcome": "accepted"}
    return receipt, proof


def original_attachment(row, binding):
    return (row.id == binding["bootAttachmentId"] and row.instance_id == binding["instanceId"]
            and row.boot_volume_id == binding["bootVolumeId"] and row.compartment_id == binding["compartmentId"]
            and row.availability_domain == binding["availabilityDomain"])


def verify_attachments(compute, binding, *, attached):
    domain, compartment, disk_id = (binding[k] for k in ("availabilityDomain", "compartmentId", "bootVolumeId"))
    boot = boot_attachments(compute, domain, compartment, boot_volume_id=disk_id)
    # A replacement attachment, including a detached historical attachment, invalidates provenance.
    if any(not original_attachment(row, binding) for row in boot):
        raise lifecycle.EvidenceError("unsafe")
    expected = ["ATTACHED"] if attached else []
    if [row.lifecycle_state for row in boot if row.lifecycle_state != "DETACHED"] != expected:
        raise lifecycle.EvidenceError("unsafe")
    data, status = lifecycle.list_all(compute.list_volume_attachments, compartment, volume_id=disk_id)
    require_read(data, status)
    if data.data:
        raise lifecycle.EvidenceError("unsafe")


def manifest(compute, network, block, writer, binding, proof):
    _, compartment, subnet, images, _ = writer
    evidence = lifecycle.reconcile(compute, network, proof, compartment, images, subnet=subnet)
    if evidence["status"] != "matched":
        raise lifecycle.EvidenceError("permission" if evidence["status"] == "denied_or_missing" else "unsafe")
    if any(evidence[group]["status"] == "denied_or_missing" for group in ("bootVolumes", "dataVolumes", "vnics")):
        raise lifecycle.EvidenceError("permission")
    _, checked = lifecycle.prepare(evidence, binding["instanceId"], time.time())
    disk = checked["bootVolumes"][0]
    if disk["id"] != binding["bootVolumeId"] or disk["attachmentId"] != binding["bootAttachmentId"]:
        raise lifecycle.EvidenceError("unsafe")
    current, status = lifecycle.read(block.get_boot_volume, binding["bootVolumeId"])
    require_read(current, status)
    disk_etag = current.headers.get("etag")
    if (not disk_etag or current.data.lifecycle_state != "AVAILABLE"
            or not disk_matches(current.data, binding["bootVolumeId"], compartment,
                                binding["availabilityDomain"], binding["imageId"])):
        raise lifecycle.EvidenceError("unsafe")
    verify_attachments(compute, binding, attached=True)
    return dict(checked, bootEtag=disk_etag)


def token(job, preview_id, binding, checked, expires, config):
    signer = [config.get(name) for name in ("tenancy", "user", "fingerprint", "region")]
    fields = [preview_id, job["launchId"], job["releaseMode"], job["executor"], expires, signer, binding, checked]
    return sha256(json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def state_response(operation, resource_id, accepted, list_operation, *args, matches):
    try:
        response = operation(resource_id)
    except oci.exceptions.ServiceError as error:
        if not accepted or error.status != 404 or error.code != "NotAuthorizedOrNotFound":
            return UNKNOWN, None
        listing, status = lifecycle.list_all(list_operation, *args)
        if listing is not None and all(item.id != resource_id for item in listing.data):
            return "TERMINATED", None
        return UNKNOWN, None
    except (oci.exceptions.RequestException, OSError):
        return UNKNOWN, None
    if not matches(response.data):
        return UNKNOWN, None
    return response.data.lifecycle_state, response


def observe(compute, block, binding, proof, accepted):
    compartment, domain, disk_id = (binding[k] for k in ("compartmentId", "availabilityDomain", "bootVolumeId"))
    instance, _ = state_response(compute.get_instance, binding["instanceId"], accepted.get("terminated"),
                                 compute.list_instances, compartment,
                                 matches=lambda i: i.id == binding["instanceId"] and i.availability_domain == domain
                                 and lifecycle.instance_matches(i, proof, compartment, binding["imageId"]))
    disk, response = state_response(block.get_boot_volume, disk_id, accepted.get("deleted"),
                                    lambda: block.list_boot_volumes(availability_domain=domain,
                                                                    compartment_id=compartment),
                                    matches=lambda v: disk_matches(v, disk_id, compartment, domain, binding["imageId"]))
    return instance, disk, response


def outcome(mode, instance, disk, target):
    result = {"ok": False, "summary": "OCI 回收结果待核对", "releaseState": "verify_required",
              "instanceState": instance, "bootVolumeState": disk, "releaseTarget": target}
    if instance == "TERMINATED":
        if disk == "AVAILABLE" and mode == "retain-boot":
            result.update(ok=True, releaseState="retained", summary="实例已回收，原启动盘仍保留")
        elif disk == "TERMINATED" and mode == "delete-boot":
            result.update(ok=True, releaseState="deleted", summary="实例与原启动盘均已回收")
        elif disk == "AVAILABLE":
            result.update(releaseState="disk_remaining", summary="实例已回收，原启动盘仍保留")
    return result


def execute(job, writer, modes, lease_deadline):
    mode = job.get("releaseMode")
    if job["executor"] != "oci" or mode not in MODES:
        raise lifecycle.EvidenceError("unsafe")
    reconcile = job.get("reconcile") is True
    if not reconcile and mode not in modes:
        raise lifecycle.EvidenceError("permission")
    binding, proof = bound_target(job, writer)
    config = writer[0]
    compute = oci.core.ComputeClient(config, **provider._client_options(oci))
    block = oci.core.BlockstorageClient(config, **provider._client_options(oci))
    target = {"instanceName": proof["name"], "bootVolumeLabel": "原启动盘",
              "bootSizeGb": provider.BOOT_GB, "availabilityDomain": provider._PLANS[job["planId"]].domain}
    if reconcile:
        instance, disk, _ = observe(compute, block, binding, proof, job.get("ociReleaseReceipt", {}))
        return {**outcome(mode, instance, disk, target), "ok": True}
    network = oci.core.VirtualNetworkClient(config, **provider._client_options(oci))
    checked = manifest(compute, network, block, writer, binding, proof)
    if job["kind"] == "release-preview":
        expires = int(time.time()) + PREVIEW_SECONDS
        return {"ok": True, "summary": "OCI 已核对实例与原启动盘", "releaseState": "ready", "releaseTarget": target,
                "releasePreview": {"token": token(job, job["id"], binding, checked, expires, config),
                                   "expiresAt": expires}}
    preview = job["releasePreview"]
    expires = preview["expiresAt"]
    if (job.get("confirmed") is not True or not 0 < expires - time.time() <= PREVIEW_SECONDS
            or time.time() + 60 >= lease_deadline
            or not compare_digest(preview["token"], token(job, job["previewId"], binding, checked, expires, config))):
        raise lifecycle.EvidenceError("confirmation_required")

    accepted = {"terminated": False, "deleted": False}
    retry = oci.retry.NoneRetryStrategy()
    try:
        response = compute.terminate_instance(binding["instanceId"], if_match=checked["etag"],
                                              preserve_boot_volume=True,
                                              preserve_data_volumes_created_at_launch=True, retry_strategy=retry)
        accepted["terminated"] = response.status in {200, 202, 204}
    except oci.exceptions.ServiceError as error:
        if error.status in {401, 403, 404}:
            raise lifecycle.EvidenceError("permission") from None
        if error.status in {409, 412}:
            raise lifecycle.EvidenceError("unsafe") from None
    except (oci.exceptions.RequestException, OSError):
        pass

    disk_submitted = False
    instance, disk = UNKNOWN, UNKNOWN
    while time.time() + 55 < lease_deadline:
        instance, disk, response = observe(compute, block, binding, proof, accepted)
        if instance == "TERMINATED":
            if mode == "retain-boot" and disk == "AVAILABLE" or disk == "TERMINATED":
                break
            if mode == "delete-boot" and disk == "AVAILABLE" and accepted["terminated"] and not disk_submitted:
                try:
                    verify_attachments(compute, binding, attached=False)
                    etag = response.headers.get("etag")
                    if etag != checked["bootEtag"] or time.time() + 28 >= lease_deadline:
                        break
                    disk_submitted = True
                    response = block.delete_boot_volume(binding["bootVolumeId"], if_match=etag, retry_strategy=retry)
                    accepted["deleted"] = response.status in {200, 202, 204}
                except (lifecycle.EvidenceError, oci.exceptions.ServiceError):
                    break
                except (oci.exceptions.RequestException, OSError):
                    pass
            elif disk == "AVAILABLE" and not accepted["terminated"]:
                break
        if not accepted["terminated"] and instance not in {"TERMINATING", "TERMINATED"}:
            break
        time.sleep(2)
    return {**outcome(mode, instance, disk, target), "ociReleaseReceipt": accepted}


def blocked(error):
    known = {"permission": "OCI 回收所需权限尚未确认", "no_evidence": "缺少实例创建时的原启动盘证据",
             "confirmation_required": "OCI 回收确认已过期或目标已变化",
             "verify_required": "OCI 回收结果待核对"}
    state = str(error)
    if state not in known:
        state = "unsafe"
    return {"ok": False, "summary": known.get(state, "OCI 实例或启动盘绑定不符合回收条件"), "releaseState": state}
