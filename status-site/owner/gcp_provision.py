"""Provision a fixed Google Compute Engine profile from the local Windows worker.

The queue stores one immutable option DTO and a unique UUID per confirmed job.
Only the worker calls launch. Preserve its result and never retry creation from
the queue after an uncertain outcome. options performs read-only preflight,
including the side-effect-free testIamPermissions methods.
"""

from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser, Error as ConfigError
from copy import copy
from datetime import datetime
from functools import partial
from ipaddress import IPv4Address, IPv4Network
from math import isfinite
import re
from subprocess import SubprocessError
import sys
from time import monotonic, sleep
from uuid import UUID

from cloud_inventory import GCP_MCP
from gcp_allowance import BILLING_API
from gcp_control import (
    COMPUTE, INSTANCE_ID, RESOURCE_NAME, _ControlError, _path, _project, _session,
)
from gcp_plans import PLAN_REGIONS, PLANS, SUBNET, VPC, resolve_plan


IMAGE_ROOT = "/compute/v1/projects/debian-cloud/global/images"
IMAGE_NAME = re.compile(r"debian-12-bookworm-v[0-9]{8}")
ARM_IMAGE_NAME = re.compile(r"debian-12-bookworm-arm64-v[0-9]{8}")
ARM_IOPS = 3000
ARM_THROUGHPUT = 140
OPTION_FIELDS = {"id", "label", "detail", "cost", "status", "reason"}
PROJECT_PERMISSIONS = (
    "compute.disks.create", "compute.disks.get", "compute.instances.create",
    "compute.instances.get", "compute.instances.setLabels", "compute.networks.use",
    "compute.zoneOperations.get", "compute.zoneOperations.list",
)
SUBNET_USE = "compute.subnetworks.use"
SUBNET_LIST = "compute.subnetworks.list"
# https://docs.cloud.google.com/compute/resource-usage#cpu_quota
REGIONAL_CPU_QUOTAS = {"e2": "CPUS", "n2": "N2_CPUS", "n2d": "N2D_CPUS", "t2d": "T2D_CPUS"}
# The API omits architecture on these fixed x86 types. Tau T2D reports it.
LEGACY_X86_SERIES = {"e2", "n2", "n2d"}
OP_FIELDS = "name,operationType,clientOperationId,targetId,targetLink,zone,status,error,httpErrorStatusCode"
INSERT_OP_FIELDS = f"{OP_FIELDS},insertTime,endTime"
VM_FIELDS = (
    "id,name,selfLink,zone,status,creationTimestamp,machineType,labels,scheduling(provisioningModel,preemptible),"
    "networkInterfaces(network,subnetwork,stackType,accessConfigs,ipv6AccessConfigs,nicType,networkIP),"
    "disks(boot,autoDelete,source,interface,type,mode),serviceAccounts,tags(items),deletionProtection"
)
DISK_FIELDS = (
    "id,name,selfLink,zone,status,description,type,sourceImage,sizeGb,users,"
    "provisionedIops,provisionedThroughput,creationTimestamp,lastAttachTimestamp,lastDetachTimestamp"
)
PREFLIGHT_TIMEOUT = 30
CREATE_TIMEOUT = 75
LOCAL_ERRORS = (AttributeError, ConfigError, ImportError, OSError, SubprocessError, TypeError, ValueError)
MANUAL = "Google 创建结果待人工核对，请在控制台检查实例、磁盘及相关操作记录"


class _Check(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class _ApiError(Exception):
    def __init__(self, status=None, disabled=False):
        self.status = status
        self.disabled = disabled


def _option(profile, status="unknown", reason=""):
    return {
        "id": profile.id,
        "label": profile.label,
        "detail": " · ".join(profile.specs),
        "cost": profile.cost,
        "status": status,
        "reason": reason,
    }


def _local_project(inventory):
    try:
        project = _project({"account": "gcp-main"}, inventory)
    except (AttributeError, TypeError, _ControlError):
        raise _Check("unavailable", "本机资产登记未配置可操作的 Google 主项目") from None

    if sys.platform.startswith("linux"):
        from google_auth import AuthorizationRequired, configured_project

        try:
            if project != configured_project():
                raise AuthorizationRequired
        except AuthorizationRequired:
            raise _Check("permission", "A1 的 Google 项目绑定未就绪") from None
        return project

    if GCP_MCP not in sys.path:
        sys.path.insert(0, GCP_MCP)
    from authorize import STATE

    root = STATE / "gcloud-ops"
    active = root / "active_config"
    name = active.read_text(encoding="utf-8").strip() if active.is_file() else "default"
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        raise _Check("unavailable", "本机 Google 操作配置无效")
    config = ConfigParser(interpolation=None)
    config.read(root / "configurations" / f"config_{name}", encoding="utf-8")
    if config.get("core", "project", fallback=None) != project:
        raise _Check("unavailable", "Google 操作配置与本机资产登记的项目不一致")
    if not config.get("core", "account", fallback="").strip():
        raise _Check("permission", "本机 Google 操作账号未配置")
    return project


def _request(session, method, url, deadline, **kwargs):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _ApiError()
    try:
        response = session.request(method, url, timeout=(min(3, remaining), min(6, remaining)),
                                   allow_redirects=False, **kwargs)
        data = response.json()
    except (OSError, ValueError):
        raise _ApiError() from None
    if response.status_code != 200:
        error = data.get("error") if isinstance(data, dict) else None
        details = error.get("details") if isinstance(error, dict) else None
        disabled = isinstance(details, list) and any(
            isinstance(detail, dict) and detail.get("reason") == "SERVICE_DISABLED"
            for detail in details
        )
        raise _ApiError(response.status_code, disabled)
    if not isinstance(data, dict):
        raise _ApiError()
    return data


def _read(session, deadline, resource, url, method="GET", **kwargs):
    try:
        return _request(session, method, url, deadline, **kwargs)
    except _ApiError as error:
        if error.disabled:
            raise _Check("unavailable", f"{resource}所需 API 不可用") from None
        if error.status in (401, 403):
            raise _Check("permission", f"Google 未授权核验{resource}") from None
        if error.status == 404:
            raise _Check("unavailable", f"找不到{resource}") from None
        raise _Check("unknown", f"暂时无法核验{resource}") from None


def _permissions(data, required, description):
    granted = data.get("permissions", [])
    if not isinstance(granted, list) or any(not isinstance(item, str) for item in granted):
        raise _Check("unknown", f"暂时无法核验{description}")
    if not set(required).issubset(granted):
        raise _Check("permission", f"Google 操作身份缺少{description}")


def _project_path(project):
    return f"/compute/v1/projects/{project}"


def _network_paths(project_path, region):
    return (f"{project_path}/global/networks/{VPC}",
            f"{project_path}/regions/{region}/subnetworks/{SUBNET}")


def _public_image(path, arm):
    if not path:
        return False
    parent, _, name = path.rpartition("/")
    pattern = ARM_IMAGE_NAME if arm else IMAGE_NAME
    return parent == IMAGE_ROOT and bool(pattern.fullmatch(name))


def _common_preflight(session, project, deadline):
    base = _project_path(project)
    billing = _read(session, deadline, "项目计费绑定", f"{BILLING_API}/projects/{project}/billingInfo")
    if billing.get("projectId", project) != project:
        raise _Check("unknown", "Google 返回的计费项目不匹配")
    if billing.get("billingEnabled") is not True or not re.fullmatch(
            r"billingAccounts/[A-Za-z0-9-]+", billing.get("billingAccountName", "") or ""):
        raise _Check("unavailable", "Google 项目未绑定启用的计费账号")

    # The installed gcloud client quota covers this IAM call without billing it
    # to the target project, where the Resource Manager API may be disabled.
    requested = list(PROJECT_PERMISSIONS)
    phoenix = sys.platform.startswith("linux")
    if phoenix:
        requested.extend((SUBNET_USE, SUBNET_LIST))
    iam = _read(session, deadline, "项目申请权限",
                f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}:testIamPermissions",
                method="POST", json={"permissions": requested},
                headers=None if phoenix else {"X-Goog-User-Project": None})
    _permissions(iam, PROJECT_PERMISSIONS, "创建、标记或读回实例所需的项目权限")
    project_subnet_grant = phoenix and SUBNET_LIST not in iam["permissions"]
    if project_subnet_grant:
        _permissions(iam, (SUBNET_USE,), "项目内使用指定私有子网的权限")

    network_path = f"{base}/global/networks/{VPC}"
    network = _read(session, deadline, "预设 VPC", COMPUTE + network_path)
    if _path(network.get("selfLink")) != network_path:
        raise _Check("unavailable", "预设 VPC 与申请配置不匹配")
    # Compute omits quotas from the response when this GET uses field projection.
    compute = _read(session, deadline, "项目全局配额", COMPUTE + base)
    if _path(compute.get("selfLink")) != base:
        raise _Check("unknown", "Google 返回的配额项目不匹配")
    return _quota_map(compute), project_subnet_grant


def _region_preflight(session, deadline, base, region_name, project_subnet_grant=False):
    label = PLAN_REGIONS[region_name]
    region_path = f"{base}/regions/{region_name}"
    region = _read(session, deadline, f"{label}区域", COMPUTE + region_path)
    if _path(region.get("selfLink")) != region_path or region.get("status") != "UP":
        raise _Check("unavailable", f"{label}区域当前不可用")
    network_path, subnet_path = _network_paths(base, region_name)
    subnet = _read(session, deadline, f"{label}区域内预设子网", COMPUTE + subnet_path)
    try:
        IPv4Network(subnet.get("ipCidrRange", ""))
    except (TypeError, ValueError):
        raise _Check("unavailable", f"{label}区域内的预设子网缺少有效的 IPv4 网段") from None
    if (_path(subnet.get("selfLink")) != subnet_path
            or _path(subnet.get("region")) != region_path
            or _path(subnet.get("network")) != network_path
            or subnet.get("stackType") != "IPV4_ONLY" or subnet.get("purpose") != "PRIVATE"):
        raise _Check("unavailable", f"{label}区域内的预设子网不符合申请配置")

    # Google's subnet-level permission test requires subnetworks.list. A1's
    # narrow project role grants use on this same project and can GET this subnet.
    if not project_subnet_grant:
        iam = _read(session, deadline, "区域子网使用权限", COMPUTE + subnet_path + "/testIamPermissions",
                    method="POST", json={"permissions": [SUBNET_USE]})
        _permissions(iam, (SUBNET_USE,), "区域子网使用权限")
    return _quota_map(region)


def _image_preflight(session, deadline, profile):
    image = _read(session, deadline, f"Debian 12 {profile.architecture} 公共镜像",
                  f"{COMPUTE}{IMAGE_ROOT}/family/{profile.image_family}")
    image_path = _path(image.get("selfLink"))
    size = str(image.get("diskSizeGb", ""))
    deprecation = (image.get("deprecated") or {}).get("state")
    if (not _public_image(image_path, profile.arm) or image.get("status") != "READY"
            or image.get("architecture") != profile.architecture or deprecation not in {None, "ACTIVE"}
            or not re.fullmatch(r"[0-9]{1,5}", size) or not 0 < int(size) <= profile.disk_gib):
        raise _Check("unavailable", "Debian 12 公共镜像当前无法用于预设启动盘")
    if profile.arm:
        features = {feature.get("type") for feature in image.get("guestOsFeatures", [])}
        if not {"GVNIC", "UEFI_COMPATIBLE"}.issubset(features):
            raise _Check("unavailable", "Arm64 启动镜像缺少 gVNIC 或 UEFI 支持")
    return image_path


def _collection(session, deadline, description, path, names, fields):
    # These filters refer only to fixed allowlist names. Each result should fit one page.
    params = {
        "filter": " OR ".join(f"(name = {name})" for name in sorted(names)),
        "fields": f"items(name,selfLink,{fields}),nextPageToken",
        "maxResults": 100,
    }
    page = _read(session, deadline, description, COMPUTE + path, params=params)
    items = page.get("items", [])
    if (page.get("nextPageToken") or not isinstance(items, list)
            or any(not isinstance(item, dict) or item.get("name") not in names for item in items)
            or len({item["name"] for item in items}) != len(items)):
        raise _Check("unknown", f"Google 返回的{description}不完整")
    return {item["name"]: item for item in items}


def _zone_catalog(session, deadline, zone_path, profiles):
    machines = _collection(session, deadline, "机型目录", f"{zone_path}/machineTypes",
                           {plan.machine for plan in profiles},
                           "zone,guestCpus,memoryMb,isSharedCpu,architecture,accelerators,deprecated(state)")
    disks = _collection(session, deadline, "磁盘类型目录", f"{zone_path}/diskTypes",
                        {plan.disk_type for plan in profiles}, "zone,validDiskSize,deprecated(state)")
    return machines, disks


def _quota_map(resource):
    quotas = resource.get("quotas")
    if (not isinstance(quotas, list)
            or any(not isinstance(item, dict) or not isinstance(item.get("metric"), str) for item in quotas)
            or len({item["metric"] for item in quotas}) != len(quotas)):
        raise _Check("unknown", "Google 未返回配额读数")
    return {item["metric"]: item for item in quotas}


def _require_quota(quotas, metric, amount, label):
    row = quotas.get(metric, {})
    limit, used = row.get("limit"), row.get("usage")
    if any(type(value) not in (int, float) or not isfinite(value) or value < 0 for value in (limit, used)):
        raise _Check("unknown", f"Google 未返回可核对的{label}配额")
    if limit - used < amount:
        raise _Check("unavailable", f"{label} 剩余配额不足，需要 {amount:g}，当前剩余 {max(0, limit - used):g}")


def _plan_quota(profile, project_quota, region_quota):
    _require_quota(project_quota, "CPUS_ALL_REGIONS", profile.vcpus, "全局 vCPU")
    _require_quota(region_quota, "INSTANCES", 1, "区域实例数")
    if profile.arm:
        # regions.get cannot identify the CPUS_PER_VM_FAMILY vm_family=C4A
        # dimension. Do not substitute the regional E2/CPUS allowance.
        raise _Check("unknown", "待核对 C4A 专用 vCPU 与 Hyperdisk Balanced 容量配额")
    metric = REGIONAL_CPU_QUOTAS.get(profile.series)
    if metric is None:
        raise _Check("unknown", "待核对机型系列专用 vCPU 配额")
    label = "区域 vCPU" if profile.series == "e2" else f"区域 {profile.series.upper()} vCPU"
    _require_quota(region_quota, metric, profile.vcpus, label)
    _require_quota(region_quota, "DISKS_TOTAL_GB", profile.disk_gib, "区域标准持久盘容量（GiB）")


def _zone_preflight(base, profile, zones, catalog):
    zone_path = f"{base}/zones/{profile.zone}"
    location = zones.get(profile.zone, {})
    if (_path(location.get("selfLink")) != zone_path or location.get("status") != "UP"
            or _path(location.get("region")) != f"{base}/regions/{profile.region}"):
        raise _Check("unavailable", f"{profile.zone} 可用区当前不可用")
    machines, disks = catalog
    for entries, collection, name in ((machines, "machineTypes", profile.machine),
                                      (disks, "diskTypes", profile.disk_type)):
        data = entries.get(name, {})
        resource_zone = data.get("zone")
        if (_path(data.get("selfLink")) != f"{zone_path}/{collection}/{name}"
                or (resource_zone != profile.zone and _path(resource_zone) != zone_path)
                or (data.get("deprecated") or {}).get("state") not in (None, "ACTIVE")):
            raise _Check("unavailable", f"{profile.zone} 的 {name} 与申请配置不匹配")
    machine = machines[profile.machine]
    architecture = machine.get("architecture", "X86_64" if profile.series in LEGACY_X86_SERIES else None)
    if (architecture != profile.architecture
            or machine.get("guestCpus") != profile.vcpus
            or machine.get("memoryMb") != profile.ram_gib * 1024
            or machine.get("isSharedCpu") is not profile.shared
            or machine.get("accelerators", []) != []):
        raise _Check("unavailable", f"{profile.machine} 的架构、vCPU、内存或加速器与申请配置不匹配")
    size = re.fullmatch(r"([0-9]+)GB-([0-9]+)GB", disks[profile.disk_type].get("validDiskSize", ""))
    if not size or not int(size[1]) <= profile.disk_gib <= int(size[2]):
        raise _Check("unavailable", f"{profile.disk_type} 不支持预设启动盘容量")
    return zone_path


def _collect(session, deadline, checks):
    def read(check):
        # Reuse the authenticated transport pool, with separate cookie jars.
        worker = copy(session)
        worker.cookies = session.cookies.copy()
        try:
            return check(worker, deadline)
        except _Check as error:
            return error
        except LOCAL_ERRORS:
            return _Check("unknown", "Google 返回的申请预检数据无法核对")

    with ThreadPoolExecutor(max_workers=5) as pool:
        return dict(zip(checks, pool.map(read, checks.values())))


def _preflight(session, project, deadline, profiles):
    base = _project_path(project)
    project_quota, project_subnet_grant = _common_preflight(session, project, deadline)
    by_zone = {}
    checks = {}
    for profile in profiles:
        by_zone.setdefault(profile.zone, []).append(profile)
        checks[profile.region] = partial(_region_preflight, base=base, region_name=profile.region,
                                         project_subnet_grant=project_subnet_grant)
        checks[profile.image_family] = partial(_image_preflight, profile=profile)
    for zone, members in by_zone.items():
        checks[zone] = partial(_zone_catalog, zone_path=f"{base}/zones/{zone}", profiles=members)
    checks["zones"] = partial(_collection, description="可用区目录", path=f"{base}/zones",
                              names=by_zone, fields="region,status")
    facts = _collect(session, deadline, checks)
    results = {}
    for profile in profiles:
        try:
            zones, catalog, image, region_quota = (
                facts[key] for key in ("zones", profile.zone, profile.image_family, profile.region)
            )
            for fact in (zones, catalog, image, region_quota):
                if isinstance(fact, _Check):
                    raise fact
            zone_path = _zone_preflight(base, profile, zones, catalog)
            results[profile.id] = (zone_path, image, project_quota, region_quota)
        except _Check as error:
            results[profile.id] = error
    return results


def options(inventory, plan_id=None):
    """Preflight the quick list or one explicitly selected profile."""
    if plan_id is None:
        profiles = PLANS.values()
    else:
        profile = resolve_plan(plan_id)
        if profile is None:
            return []
        profiles = (profile,)
    try:
        project = _local_project(inventory)
        with _session(project) as session:
            checks = _preflight(session, project, monotonic() + PREFLIGHT_TIMEOUT, profiles)
            results = []
            for profile in profiles:
                try:
                    result = checks[profile.id]
                    if isinstance(result, _Check):
                        raise result
                    _plan_quota(profile, *result[2:])
                except _Check as error:
                    results.append(_option(profile, error.status, str(error)))
                else:
                    reason = ("已核对项目权限、指定私网、机型和配额；提交时 Google 核验目标子网权限及容量"
                              if sys.platform.startswith("linux") else "已核对机型、现有子网和项目配额，实际库存由 Google 分配")
                    results.append(_option(profile, "ready", reason))
            return results
    except _Check as error:
        status, reason = error.status, str(error)
    except _ControlError as error:
        status, reason = "permission", str(error)
    except LOCAL_ERRORS:
        status, reason = "unknown", "本机暂时无法核验 Google 申请配置"
    return [_option(profile, status, reason) for profile in profiles]


def _job(plan, job_id):
    if (not isinstance(plan, dict) or set(plan) != OPTION_FIELDS
            or any(not isinstance(value, str) for value in plan.values())):
        raise _Check("unavailable", "Google 申请选项无效，请刷新面板")
    profile = resolve_plan(plan["id"])
    if profile is None or plan["status"] != "ready":
        raise _Check("unavailable", "Google 申请选项当前不可提交，请刷新面板")
    try:
        request_id = job_id if isinstance(job_id, UUID) else UUID(job_id)
    except (AttributeError, TypeError, ValueError):
        raise _Check("unavailable", "Google 申请任务 UUID 无效") from None
    if not request_id.int:
        raise _Check("unavailable", "Google 申请任务 UUID 无效")
    return profile, str(request_id), f"owner-{request_id.hex}"


def _instance(session, target, deadline):
    return _optional_get(session, target, deadline, VM_FIELDS)


def _optional_get(session, target, deadline, fields):
    try:
        return _request(session, "GET", COMPUTE + target, deadline, params={"fields": fields})
    except _ApiError as error:
        if error.status == 404:
            return None
        raise


def _prior_operation(session, zone_path, request_id, deadline, fields=INSERT_OP_FIELDS):
    page = _request(session, "GET", f"{COMPUTE}{zone_path}/operations", deadline,
                    params={"filter": f"clientOperationId = {request_id}",
                            "fields": f"items({fields}),nextPageToken", "maxResults": 2})
    items = page.get("items", [])
    if (not isinstance(items, list) or len(items) > 1 or page.get("nextPageToken")
            or any(not isinstance(item, dict) for item in items)):
        raise _Check("unknown", MANUAL)
    return items[0] if items else None


def _wait_operation(session, operation, zone_path, target, request_id, deadline):
    name = operation.get("name")
    if not isinstance(name, str) or not RESOURCE_NAME.fullmatch(name):
        raise _Check("unknown", MANUAL)
    operation_url = f"{COMPUTE}{zone_path}/operations/{name}"
    seen_id = None
    while True:
        instance_id = operation.get("targetId")
        if (operation.get("name") != name or operation.get("operationType") != "insert"
                or operation.get("clientOperationId") != request_id
                or _path(operation.get("zone")) != zone_path
                or _path(operation.get("targetLink")) != target
                or (seen_id is not None and instance_id != seen_id)):
            raise _Check("unknown", MANUAL)
        if instance_id is not None and instance_id != "0":
            if not _numeric_id(instance_id):
                raise _Check("unknown", MANUAL)
            seen_id = instance_id
        if operation.get("status") == "DONE":
            if operation.get("error") or operation.get("httpErrorStatusCode"):
                raise _Check("unavailable", "Google 报告实例创建失败，请核对操作记录和磁盘状态")
            if seen_id:
                return operation
            raise _Check("unknown", MANUAL)
        remaining = deadline - monotonic()
        if operation.get("status") not in {"PENDING", "RUNNING"} or remaining <= 0:
            raise _Check("unknown", MANUAL)
        sleep(min(2, remaining))
        operation = _request(session, "GET", operation_url, deadline, params={"fields": INSERT_OP_FIELDS})


def _instance_body(base, zone_path, image_path, name, request_id, profile):
    network, subnet = _network_paths(base, profile.region)
    nic = {"network": COMPUTE + network, "subnetwork": COMPUTE + subnet, "stackType": "IPV4_ONLY"}
    init = {"diskName": name, "sourceImage": COMPUTE + image_path, "diskSizeGb": str(profile.disk_gib),
            "diskType": COMPUTE + f"{zone_path}/diskTypes/{profile.disk_type}",
            "description": f"owner-job:{request_id}"}
    disk = {"boot": True, "autoDelete": True, "type": "PERSISTENT", "mode": "READ_WRITE",
            "initializeParams": init}
    if profile.arm:
        nic["nicType"] = "GVNIC"
        disk["interface"] = "NVME"
        init.update(provisionedIops=str(ARM_IOPS), provisionedThroughput=str(ARM_THROUGHPUT))
    return {
        "name": name,
        "machineType": COMPUTE + f"{zone_path}/machineTypes/{profile.machine}",
        "labels": {"owner-job": request_id, "owner-plan": profile.id},
        "scheduling": {"provisioningModel": "STANDARD", "preemptible": False},
        "networkInterfaces": [nic],
        "disks": [disk],
    }


def _verify_instance(session, vm, target, instance_id, zone_path, body, deadline, *, profile):
    if (not vm or vm.get("id") != instance_id or vm.get("name") != body["name"]
            or _path(vm.get("selfLink")) != target or _path(vm.get("zone")) != zone_path
            or _path(vm.get("machineType")) != _path(body["machineType"])
            or vm.get("labels") != body["labels"] or vm.get("serviceAccounts")
            or (vm.get("tags") or {}).get("items")):
        raise _Check("unknown", MANUAL)
    nics, disks = vm.get("networkInterfaces", []), vm.get("disks", [])
    if len(nics) != 1 or len(disks) != 1:
        raise _Check("unknown", MANUAL)
    disk_path = f"{zone_path}/disks/{body['name']}"
    nic, attachment = nics[0], disks[0]
    expected = body["networkInterfaces"][0]
    scheduling = vm.get("scheduling") or {}
    if (_path(nic.get("network")) != _path(expected["network"])
            or _path(nic.get("subnetwork")) != _path(expected["subnetwork"])
            or nic.get("stackType") != "IPV4_ONLY" or nic.get("accessConfigs") or nic.get("ipv6AccessConfigs")
            or scheduling.get("provisioningModel") != "STANDARD" or scheduling.get("preemptible") is True
            or attachment.get("boot") is not True or attachment.get("autoDelete") is not True
            or attachment.get("type") != "PERSISTENT" or attachment.get("mode") != "READ_WRITE"
            or (profile.arm and (attachment.get("interface") != "NVME" or nic.get("nicType") != "GVNIC"))
            or _path(attachment.get("source")) != disk_path):
        raise _Check("unknown", MANUAL)
    disk = _request(session, "GET", COMPUTE + disk_path, deadline, params={"fields": DISK_FIELDS})
    image_path = _path(disk.get("sourceImage"))
    init = body["disks"][0]["initializeParams"]
    if (_path(disk.get("selfLink")) != disk_path or _path(disk.get("zone")) != zone_path
            or disk.get("name") != body["name"] or disk.get("description") != init["description"]
            or not _numeric_id(disk.get("id")) or _path(disk.get("type")) != _path(init["diskType"])
            or str(disk.get("sizeGb")) != str(profile.disk_gib) or not _public_image(image_path, profile.arm)
            or (profile.arm and (str(disk.get("provisionedIops")) != init["provisionedIops"]
                                 or str(disk.get("provisionedThroughput")) != init["provisionedThroughput"]))
            or image_path != _path(init["sourceImage"])
            or [_path(user) for user in disk.get("users", [])] != [target]):
        raise _Check("unknown", MANUAL)
    return disk


def _numeric_id(value):
    return isinstance(value, str) and bool(INSTANCE_ID.fullmatch(value)) and int(value) < 2**64


def _running_ip(vm):
    if vm.get("status") != "RUNNING":
        return None
    try:
        address = IPv4Address(vm["networkInterfaces"][0]["networkIP"])
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    return str(address) if address.is_private and not address.is_unspecified else None


def _disk_created_with_instance(disk, vm, operation, dispatch_started_at):
    try:
        times = tuple(datetime.fromisoformat(value) for value in (
            dispatch_started_at, operation["insertTime"], vm["creationTimestamp"],
            disk["creationTimestamp"], disk["lastAttachTimestamp"], operation["endTime"],
        ))
    except (KeyError, TypeError, ValueError):
        return False
    if any(value.utcoffset() is None for value in times):
        return False
    dispatched, inserted, vm_created, disk_created, attached, finished = times
    # Compute can initialize the boot disk before it records insertTime.
    return (dispatched <= inserted <= finished and dispatched <= vm_created <= attached <= finished
            and dispatched <= disk_created <= attached
            and disk.get("lastDetachTimestamp") in (None, ""))


def _collect_launch(session, operation, zone_path, target, request_id, body, profile, deadline, *,
                    dispatch_started_at):
    operation = _wait_operation(session, operation, zone_path, target, request_id, deadline)
    instance_id = operation["targetId"]
    while monotonic() < deadline:
        vm = _instance(session, target, deadline)
        if vm and vm.get("status") not in {"PROVISIONING", "STAGING", "PENDING"}:
            disk = _verify_instance(session, vm, target, instance_id, zone_path, body, deadline,
                                    profile=profile)
            if not _disk_created_with_instance(disk, vm, operation, dispatch_started_at):
                raise _Check("unknown", MANUAL)
            if _running_ip(vm) and disk.get("status") == "READY":
                return instance_id, disk["id"], operation["name"]
            if vm.get("status") != "RUNNING" or disk.get("status") not in {"CREATING", "RESTORING", "READY"}:
                break
        sleep(min(2, max(0, deadline - monotonic())))
    raise _Check("unknown", MANUAL)


def _create(session, project, request_id, name, profile, preflight):
    import gcp_lifecycle

    zone_path, image_path, project_quota, region_quota = preflight
    deadline = monotonic() + CREATE_TIMEOUT
    collection = f"{zone_path}/instances"
    target = f"{collection}/{name}"
    binding = gcp_lifecycle.insert_binding(request_id)
    vm = _instance(session, target, deadline)
    prior = _prior_operation(session, zone_path, request_id, deadline)
    if binding is not None or prior is not None or vm is not None:
        if (binding is None or (binding.project, binding.plan_id) != (project, profile.id)
                or not binding.dispatch_started_at or not _public_image(binding.image_path, profile.arm)
                or prior is None):
            raise _Check("unknown", MANUAL)
        body = _instance_body(_project_path(project), zone_path, binding.image_path, name, request_id, profile)
        operation = prior
    else:
        if _optional_get(session, f"{zone_path}/disks/{name}", deadline, "id") is not None:
            raise _Check("unknown", "同名启动盘已存在，已阻断申请，请核对 Google 控制台")
        _plan_quota(profile, project_quota, region_quota)
        body = _instance_body(_project_path(project), zone_path, image_path, name, request_id, profile)
        binding = gcp_lifecycle.claim_insert(request_id, project, profile.id, image_path)
        if binding is None:
            raise _Check("unknown", MANUAL)
        try:
            operation = _request(session, "POST", COMPUTE + collection, deadline,
                                 params={"requestId": request_id, "fields": INSERT_OP_FIELDS}, json=body)
        except _ApiError as error:
            if error.status not in {None, 408, 409, 429, 500, 502, 503, 504}:
                raise
            operation = None
    if operation is not None:
        try:
            return _collect_launch(session, operation, zone_path, target, request_id, body, profile,
                                   deadline, dispatch_started_at=binding.dispatch_started_at)
        except _Check as error:
            if error.status != "unknown":
                raise
        except _ApiError:
            pass
    # Reconcile a timed-out insert or operation poll with reads only.
    deadline = monotonic() + 20
    operation = _prior_operation(session, zone_path, request_id, deadline)
    if operation is None:
        raise _Check("unknown", MANUAL)
    return _collect_launch(session, operation, zone_path, target, request_id, body, profile,
                           deadline, dispatch_started_at=binding.dispatch_started_at)


def launch(plan, job_id, inventory):
    """Submit one allowlisted insert and confirm its operation and resource identity."""
    import gcp_lifecycle

    creating = False
    try:
        profile, request_id, name = _job(plan, job_id)
        project = _local_project(inventory)
        if (gcp_lifecycle.load_evidence(request_id) is not None
                or gcp_lifecycle.insert_binding(request_id) is not None):
            return gcp_lifecycle.launch_status(plan, request_id, inventory)
        with _session(project) as session:
            deadline = monotonic() + PREFLIGHT_TIMEOUT
            checks = _preflight(session, project, deadline, (profile,))
            preflight = checks[profile.id]
            if isinstance(preflight, _Check):
                raise preflight
            creating = True
            instance_id, disk_id, operation = _create(session, project, request_id, name, profile, preflight)
            gcp_lifecycle.save_evidence(request_id, project, profile.id, instance_id, disk_id, operation)
    except _Check as error:
        return {"ok": False, "summary": str(error)}
    except _ControlError as error:
        return {"ok": False, "summary": str(error)}
    except (_ApiError, *LOCAL_ERRORS):
        return {"ok": False, "summary": MANUAL if creating else "本机暂时无法核验 Google 申请配置"}
    except gcp_lifecycle.EvidenceError:
        return {"ok": False, "summary": "无法保存 Google 申请归属凭据，请核对实际实例和启动盘"}
    return {"ok": True, "summary": f"Google 实例已在 {profile.zone} 运行，启动盘已就绪，SSH 待核验"}


def inspect(plan, launch_job_id, inventory, *, attachments_frozen=False):
    import gcp_lifecycle

    return gcp_lifecycle.inspect(plan, launch_job_id, inventory, attachments_frozen=attachments_frozen)


release_preview = inspect


def stop(plan, launch_job_id, inventory, *, preview=None, release_job_id=None, attachments_frozen=False):
    import gcp_lifecycle

    return gcp_lifecycle.release(plan, launch_job_id, inventory, preview=preview,
                                 release_job_id=release_job_id, attachments_frozen=attachments_frozen)
