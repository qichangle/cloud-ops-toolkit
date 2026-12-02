"""Run in the existing OCI read-only SDK environment."""

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
from hashlib import sha256
import json
import os
from pathlib import Path
import sys
from time import monotonic

import oci
from oci_cost import query_status, report, request_for, window, windows_observation


CLIENT_OPTIONS = {"timeout": (4, 8), "retry_strategy": oci.retry.NoneRetryStrategy()}
ACCOUNT = "oci-main"
PHOENIX = "us-phoenix-1"
PROVISION_COMPARTMENT = "cloudops-compute"
# This digest pins the existing root-private A1 provisioner scope without publishing its OCID.
PROVISION_COMPARTMENT_PIN = os.environ.get("CLOUDOPS_OCI_COMPARTMENT_SHA256")


def locator(region, kind, resource_id):
    return "oci-" + sha256(f"{region}\0{kind}\0{resource_id}".encode()).hexdigest()


def rows(client_method, *, deadline, **kwargs):
    result, seen = [], set()
    page = None
    while monotonic() < deadline:
        # The SDK bulk pagination wrapper supplies its own retries despite CLIENT_OPTIONS.
        response = client_method(**kwargs, page=page)
        result.extend(response.data)
        page = response.next_page
        if not page:
            return result
        if page in seen:
            raise ValueError("OCI inventory pagination repeated")
        seen.add(page)
    raise TimeoutError("OCI inventory pagination exceeded its deadline")


def owned_rows(client_method, compartment, deadline):
    result = rows(client_method, compartment_id=compartment, deadline=deadline)
    if any(row.compartment_id != compartment or not row.id or not row.lifecycle_state for row in result):
        raise ValueError("OCI inventory row does not match requested scope")
    return [row for row in result if row.lifecycle_state != "TERMINATED"]


def project_vm(vm, region, scope):
    identifier = locator(region, "instance", vm.id)
    details = vm.shape_config
    ocpus = details.ocpus if details else None
    memory = details.memory_in_gbs if details else None
    spec = vm.shape
    if ocpus is not None and memory is not None:
        spec = f"{spec} · {ocpus:g} OCPU / {memory:g} GB"
    # The existing asset view joins registered SSH hosts by name. Give discovered
    # instances a distinct stable name so a reused cloud name can't inherit samples.
    name = (f"{scope} / {vm.display_name} · {identifier[4:16]}"
            if scope == PROVISION_COMPARTMENT else vm.display_name)
    return {"id": identifier, "name": name, "displayName": vm.display_name,
            "account": ACCOUNT, "source": "OCI Compute ListInstances", "region": region, "scope": scope,
            "state": vm.lifecycle_state, "spec": spec, "shape": vm.shape, "ocpus": ocpus, "memoryGb": memory,
            "location": vm.availability_domain.rsplit(":", 1)[-1]}


def instances(config, deadline):
    client = oci.core.ComputeClient(config, **CLIENT_OPTIONS)
    return instance_rows(client, config["tenancy"], config["region"], "根隔间", deadline)


def instance_rows(client, compartment, region, scope, deadline):
    return [project_vm(vm, region, scope) for vm in owned_rows(client.list_instances, compartment, deadline)]


def provisioning_scope(config, deadline):
    identity = oci.identity.IdentityClient(config, **CLIENT_OPTIONS)
    root = config["tenancy"]
    compartments = rows(identity.list_compartments, compartment_id=root, name=PROVISION_COMPARTMENT,
                        lifecycle_state="ACTIVE", access_level="ACCESSIBLE", deadline=deadline)
    matches = [row.id for row in compartments
               if row.name == PROVISION_COMPARTMENT and row.compartment_id == root and row.lifecycle_state == "ACTIVE"
               and sha256(row.id.encode()).hexdigest() == PROVISION_COMPARTMENT_PIN]
    if len(matches) != 1:
        raise ValueError("Provisioning compartment is not uniquely verified")
    return matches[0]


def provisioning_inventory(config, deadline):
    region = config["region"]
    result = {"scope": PROVISION_COMPARTMENT, "account": ACCOUNT, "region": region,
              "checkedAt": dt.datetime.now(dt.timezone.utc).isoformat(),
              "status": "unverified", "vms": None, "bootVolumes": None}
    if region != PHOENIX:
        result["status"] = "out_of_scope"
        return result
    try:
        compartment = provisioning_scope(config, deadline)
    except Exception:
        return result

    def boot():
        client = oci.core.BlockstorageClient(config, **CLIENT_OPTIONS)
        return [
            {"id": locator(region, "boot", volume.id), "name": volume.display_name, "account": ACCOUNT,
             "source": "OCI Block Volume ListBootVolumes", "scope": PROVISION_COMPARTMENT, "region": region,
             "location": volume.availability_domain.rsplit(":", 1)[-1],
             "state": volume.lifecycle_state, "sizeGib": volume.size_in_gbs}
            for volume in owned_rows(client.list_boot_volumes, compartment, deadline)
        ]

    def vms():
        client = oci.core.ComputeClient(config, **CLIENT_OPTIONS)
        return instance_rows(client, compartment, region, PROVISION_COMPARTMENT, deadline)

    with ThreadPoolExecutor(max_workers=2) as pool:
        for key, task in (("vms", pool.submit(vms)), ("bootVolumes", pool.submit(boot))):
            try:
                result[key] = task.result()
            except Exception:
                pass
    if all(result[key] is not None for key in ("vms", "bootVolumes")):
        result["status"] = "verified"
    elif any(result[key] is not None for key in ("vms", "bootVolumes")):
        result["status"] = "partial"
    return result


def storage(config, deadline):
    client = oci.core.BlockstorageClient(config, **CLIENT_OPTIONS)
    root = config["tenancy"]
    # Omit the availability-domain filter to include all domains in this region.
    boot = rows(client.list_boot_volumes, compartment_id=root, deadline=deadline)
    block = rows(client.list_volumes, compartment_id=root, deadline=deadline)
    sizes = {volume.id: volume.size_in_gbs for volume in boot + block if volume.lifecycle_state != "TERMINATED"}
    return {"count": len(sizes), "gib": sum(sizes.values()),
            "scope": f"{config['region']} · 根隔间 · 启动卷及块卷"}


def month_cost(config, now):
    start, end = window(now)
    try:
        client = oci.usage_api.UsageapiClient(config, **CLIENT_OPTIONS)
        request = request_for(oci.usage_api.models.RequestSummarizedUsagesDetails, config["tenancy"], start, end)
        status, cost = report(client, request, start, end)
    except oci.exceptions.ServiceError as error:
        status, cost = query_status(error), None
    except Exception:
        status, cost = "query_failed", None
    return windows_observation(status, cost, now)


def snapshot(config):
    deadline = monotonic() + 24
    with ThreadPoolExecutor(max_workers=3) as pool:
        sections = {
            "vms": pool.submit(instances, config, deadline),
            "storage": pool.submit(storage, config, deadline),
        }
        if config["region"] == PHOENIX:
            sections["provisioningInventory"] = pool.submit(provisioning_inventory, config, deadline)
        result = {}
        for section, task in sections.items():
            try:
                result[section] = task.result()
            except Exception:
                result[section] = None
    if config["region"] == PHOENIX:
        result = project_inventory(result)
    return result


def project_inventory(result):
    scoped = result.get("provisioningInventory") or {}
    root = result["vms"]
    found = scoped.get("vms")
    result["instanceCoverage"] = {"root": "verified" if root is not None else "unverified",
                                  "provisioning": "verified" if found is not None else "unverified"}
    result["instanceScope"] = f"{PHOENIX} · 根隔间及 {PROVISION_COMPARTMENT}"
    # The site treats a list as a complete count. Unknown coverage is represented as null.
    result["vms"] = list({vm["id"]: vm for vm in root + found}.values()) if root is not None and found is not None else None
    boot = scoped.get("bootVolumes")
    storage = result["storage"]
    if storage is not None and boot is not None:
        sizes = {row["id"]: row["sizeGib"] for row in boot}
        if all(type(size) is int and size >= 0 for size in sizes.values()):
            result["storage"] = {**storage, "count": storage["count"] + len(sizes),
                                 "gib": storage["gib"] + sum(sizes.values()),
                                 "scope": storage["scope"] + f"；{PROVISION_COMPARTMENT} · 启动卷"}
    return result


if __name__ == "__main__":
    now = dt.datetime.now(dt.timezone.utc)
    cost_only = "--cost-only" in sys.argv[3:]
    try:
        config = oci.config.from_file(os.environ.get("CLOUDOPS_OCI_CONFIG", str(Path.home() / ".oci/config")), sys.argv[1])
        config["region"] = sys.argv[2]
    except (OSError, oci.exceptions.ConfigFileNotFound, oci.exceptions.InvalidConfig,
            oci.exceptions.ProfileNotFound):
        if not cost_only:
            raise SystemExit("OCI inventory credentials unavailable") from None
        result = windows_observation("auth_unavailable", None, now)
    else:
        result = month_cost(config, now) if cost_only else snapshot(config)
    print(json.dumps(result, allow_nan=False))
