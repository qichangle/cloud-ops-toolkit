"""Phoenix OCI launch options for the Windows owner worker.

The worker must validate the owner's confirmation before calling launch().
To enable it, point CLOUDOPS_OCI_PROVISION_CONFIG at a private, local JSON file
with enabled=true, config_file (absolute OCI credentials file), profile (an
independent signing user in the same tenancy), compartment_id (an existing
non-root compartment), subnet_id (an existing private subnet), ssh_public_key
(one OpenSSH public key), and images (mapping from option IDs to image OCIDs).
The operator must verify the scoped IAM grants before setting enabled=true.
Never put this file or its values in the asset inventory or upload it.

The reader needs AD discovery, INSTANCE_READ, COMPUTE_CAPACITY_REPORT_CREATE,
and read resource-availability for the target compartment. The shape catalog
uses INSTANCE_INSPECT for ListShapes. For the writer,
scope INSTANCE_CREATE, VNIC_CREATE and VNIC_ATTACH to the target compartment,
SUBNET_READ and SUBNET_ATTACH to the approved subnet, and INSTANCE_IMAGE_READ
to the approved images where OCI policy variables permit it.
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from uuid import UUID

from oci_shapes import (A1_FLEX, BOOT_GB, BOOT_VPUS_PER_GB, DOMAIN, E2_MICRO,
                        FAST_PLANS, LEGACY_IDS, LIMITS_SOURCE, PLANS as _PLANS, REGION,
                        SHAPES_SOURCE, boot_pricing, compute_pricing,
                        all_preset_details, preset_details, shape_details)

READER = "CLOUDOPS_READONLY"
WRITE_ENV = "CLOUDOPS_OCI_PROVISION_CONFIG"
BOOT_LIMITS = (("block-storage", "total-storage-gb", BOOT_GB),
               ("block-storage", "volume-count", 1))
PERMISSION = "本机尚未启用专用 OCI 申请权限"
UNKNOWN = "OCI 申请结果未确认。请先在控制台按作业标签人工核对，避免重复申请"
STORAGE = "启动盘不含免付费额度约 USD {:.6f}/小时（{} GB、{} VPU/GB，按 730 小时/月折算），随卷保留计费。".format(
    boot_pricing()["hour"], BOOT_GB, BOOT_VPUS_PER_GB)
NETWORK = "使用已登记的私有子网，不分配公网 IPv4 或 IPv6。"


class _Check(Exception):
    def __init__(self, status, reason):
        self.status = status
        self.reason = reason


def _registered(inventory):
    return any(account.get("id") == "oci-main" and account.get("type") == "oci"
               and account.get("region") == REGION and account.get("profile") == READER
               for account in inventory.get("accounts", ()))


def _row(plan_id, status, reason):
    plan = _PLANS[plan_id]
    rate = compute_pricing(plan.shape, plan.flex)
    if plan.shape == E2_MICRO:
        compute = "Always Free 适用资格及剩余名额待核对，计算未列通用费率。"
    else:
        basis = "超出免付费额度" if plan.shape == A1_FLEX else "PAYG 目录价"
        compute = f"计算 {basis} USD {rate['hour']:.4f}/小时。"
    cores = "1 OCPU（基线 1/8）" if plan.shape == E2_MICRO else f"{plan.ocpus} OCPU"
    detail = f"{plan.shape} · {plan.architecture} · {cores} / {plan.memory_gb} GB · {REGION} · {NETWORK}"
    if plan_id not in FAST_PLANS:
        detail = f"{plan.domain} · " + detail
    return {"id": plan_id, "label": plan.label, "detail": detail,
            "cost": compute + STORAGE + f"Oracle 公开目录，查询于 {boot_pricing()['queriedOn']}。",
            "status": status, "reason": reason}


def _result(ok, summary):
    return {"ok": ok, "summary": summary}


def _sdk_process(action, payload):
    from cloud_inventory import OCI_PYTHON

    proc = subprocess.run(
        [OCI_PYTHON, "-B", str(Path(__file__).resolve()), action],
        input=json.dumps(payload).encode("ascii"), capture_output=True, check=True, timeout=95,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    return json.loads(proc.stdout)


def options(inventory, plan_id=None):
    """Return fresh, read-only options with the public DTO fields."""
    if not _registered(inventory) or (plan_id is not None and plan_id not in _PLANS):
        return []
    try:
        return _sdk_process("options", {"plan": plan_id})
    except (OSError, ValueError, subprocess.SubprocessError):
        status = "unknown" if os.environ.get(WRITE_ENV) else "permission"
        reason = "本机 OCI 查询未完成" if status == "unknown" else PERMISSION + "。本轮容量和配额未确认"
        return [_row(key, status, reason) for key in (FAST_PLANS if plan_id is None else (plan_id,))]


def catalog(inventory):
    """Read the Phoenix shape list without performing launch preflight."""
    if not _registered(inventory):
        return _catalog_result("unregistered", None, {})
    try:
        return _sdk_process("catalog", {})
    except (OSError, ValueError, subprocess.SubprocessError):
        return _catalog_result("unknown", None, {})


def _launch_arguments(plan, job_id):
    if isinstance(plan, dict):
        plan_id = plan.get("id")
        if not isinstance(plan_id, str) or plan_id not in _PLANS or plan.get("status") != "ready":
            raise ValueError("Invalid OCI plan")
        if plan_id not in LEGACY_IDS:
            reason = plan.get("reason")
            if not isinstance(reason, str) or plan != _row(plan_id, "ready", reason):
                raise ValueError("OCI preset confirmation does not match")
    elif isinstance(plan, str) and plan in LEGACY_IDS:
        plan_id = plan
    else:
        raise ValueError("Invalid OCI plan")
    job = UUID(job_id)
    if not job.int or str(job) != job_id:
        raise ValueError("Invalid job ID")
    return plan_id, job.hex


def launch(plan, job_id, inventory):
    """Apply a previously confirmed allowlisted plan once, without replays."""
    if not _registered(inventory):
        return _result(False, "OCI 申请目标与本机登记不符")
    try:
        _launch_arguments(plan, job_id)
    except (ValueError, TypeError, AttributeError):
        return _result(False, "OCI 申请缺少有效的方案或作业编号")
    if not os.environ.get(WRITE_ENV):
        return _result(False, PERMISSION)
    try:
        return _sdk_process("launch", {"plan": plan, "job": job_id})
    except (OSError, ValueError, subprocess.SubprocessError):
        return _result(False, UNKNOWN)


def _local_path(value):
    path = Path(value)
    if not path.is_absolute() or path.drive.startswith("\\\\"):
        raise ValueError("Expected local file")
    return path


def _ocid(value, kind):
    # Older resources use phx, and platform image IDs can have an empty reserved field.
    region = r"(?:phx|us-phoenix-1)\.\.?" if kind != "compartment" else r"\."
    if not isinstance(value, str) or not re.fullmatch(rf"ocid1\.{kind}\.oc1\.{region}[a-z0-9]+", value):
        raise ValueError("Invalid resource binding")
    return value


def _public_key(value):
    from cryptography.hazmat.primitives.serialization import load_ssh_public_key

    if not isinstance(value, str) or not value.isprintable() or len(value) > 8192:
        raise ValueError("Invalid SSH public key")
    kind, encoded, *_ = value.split()
    if kind not in ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"):
        raise ValueError("Unsupported SSH public key")
    key = f"{kind} {encoded}"
    load_ssh_public_key(key.encode("ascii"))
    return key


def _writer(oci, reader):
    path = os.environ.get(WRITE_ENV)
    if not path:
        raise _Check("permission", PERMISSION)
    try:
        settings = json.loads(_local_path(path).read_text(encoding="utf-8"))
        if settings["enabled"] is not True:
            raise _Check("permission", PERMISSION)
        profile = settings["profile"]
        if not isinstance(profile, str) or not profile.strip() or profile.casefold() in {"default", READER.casefold()}:
            raise ValueError("An independent profile is required")
        credentials = oci.config.from_file(str(_local_path(settings["config_file"])), profile)
        oci.config.validate_config(credentials)
        if credentials["tenancy"] != reader["tenancy"] or credentials["user"] == reader["user"]:
            raise ValueError("An independent user in the registered tenancy is required")
        compartment = _ocid(settings["compartment_id"], "compartment")
        subnet = _ocid(settings["subnet_id"], "subnet")
        images = {key: _ocid(value, "image") for key, value in settings["images"].items() if key in _PLANS}
        originals = {_PLANS[key].architecture: images[key] for key in LEGACY_IDS if key in images}
        if any(image != originals.get(_PLANS[key].architecture) for key, image in images.items() if key not in FAST_PLANS):
            raise ValueError("Expanded presets require the registered architecture image")
        if not images:
            raise ValueError("Expected a fixed image")
        return dict(credentials, region=REGION), compartment, subnet, images, _public_key(settings["ssh_public_key"])
    except _Check:
        raise
    except Exception:
        raise _Check("permission", "本机专用 OCI 申请配置未通过校验") from None


def _client_options(oci):
    return {"timeout": (4, 8), "retry_strategy": oci.retry.NoneRetryStrategy()}


def _read(oci, reason, method, *args, **kwargs):
    try:
        return method(*args, **kwargs).data
    except oci.exceptions.ServiceError as error:
        if error.status in (401, 403, 404):
            raise _Check("permission", reason + "。请核对读取权限和登记范围") from None
        raise _Check("unknown", reason) from None
    except Exception:
        raise _Check("unknown", reason) from None


def _availability_domains(oci, config):
    identity = oci.identity.IdentityClient(config, **_client_options(oci))
    domains = _read(oci, "凤凰城可用域未确认", identity.list_availability_domains, config["tenancy"])
    result = {row.name.rsplit(":", 1)[-1]: row.name for row in domains}
    if len(result) != len(domains):
        raise _Check("unknown", "可用域回读含重复名称")
    return result


def _list_shapes(oci, client, compartment, domain):
    return _read(oci, "无法读取该隔间的可用域规格清单", oci.pagination.list_call_get_all_results,
                 client.list_shapes, compartment, availability_domain=domain)


def _catalog_result(status, queried_at, domains, shapes=None):
    return {
        "status": status, "region": REGION, "queriedAt": queried_at, "source": SHAPES_SOURCE,
        "scope": "tenancy_shape_listing", "domains": domains, "shapes": shapes or [],
        "presets": preset_details(), "allPresets": all_preset_details(),
        "bootPricing": boot_pricing(), "quotaSource": LIMITS_SOURCE,
        "note": "OCI 按租户和可用域返回规格。目录不检查专用隔间的容量、配额和提交权限。",
    }


def _sdk_catalog(oci, reader):
    queried_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        domains = _availability_domains(oci, reader)
    except _Check as error:
        return _catalog_result(error.status, queried_at, {})
    compute = oci.core.ComputeClient(reader, **_client_options(oci))
    details, rows = {}, []
    with ThreadPoolExecutor(max_workers=3) as pool:
        pending = {name: pool.submit(_list_shapes, oci, compute, reader["tenancy"], domain)
                   for name, domain in sorted(domains.items())}
        for name, request in pending.items():
            try:
                shapes = sorted(request.result(), key=lambda shape: shape.shape)
            except _Check as error:
                details[name] = {"status": error.status, "reason": error.reason, "shapeCount": None}
            else:
                details[name] = {"status": "ok", "reason": None, "shapeCount": len(shapes)}
                rows.extend({"availabilityDomain": name, **shape_details(shape)} for shape in shapes)
    succeeded = sum(row["status"] == "ok" for row in details.values())
    status = "unknown" if not succeeded else "ok" if succeeded == len(details) else "partial"
    return _catalog_result(status, queried_at, details, rows)


def _capacity(oci, client, compartment, domain, plan):
    models = oci.core.models
    shape = models.CreateCapacityReportShapeAvailabilityDetails(instance_shape=plan.shape)
    if plan.flex:
        shape.instance_shape_config = models.CapacityReportInstanceShapeConfig(
            ocpus=plan.ocpus, memory_in_gbs=plan.memory_gb)
    request = models.CreateComputeCapacityReportDetails(
        compartment_id=compartment, availability_domain=domain, shape_availabilities=[shape])
    report = _read(oci, "容量报告未确认", client.create_compute_capacity_report, request)
    _host_capacity(plan, report.shape_availabilities or [])


def _quota(oci, config, compartment, domain, service, name):
    client = oci.limits.LimitsClient(config, **_client_options(oci))
    data = _read(oci, "服务配额未确认", client.get_resource_availability,
                 service, name, compartment, availability_domain=domain)
    available = data.fractional_availability if data.fractional_availability is not None else data.available
    if type(available) not in (int, float) or not math.isfinite(available) or available < 0:
        raise _Check("unknown", "服务配额未返回可用值")
    return available


def _host_capacity(plan, report):
    rows = [row for row in report if row.instance_shape == plan.shape]
    if len(rows) != 1:
        raise _Check("unknown", "容量报告未返回唯一规格结果")
    row = rows[0]
    if plan.flex:
        shape = row.instance_shape_config
        if shape is None or (shape.ocpus, shape.memory_in_gbs) != plan.flex:
            raise _Check("unknown", "容量报告未确认所选 OCPU 和内存")
    if row.availability_status in ("OUT_OF_HOST_CAPACITY", "HARDWARE_NOT_SUPPORTED") or row.available_count == 0:
        raise _Check("unavailable", "报告显示所选规格无主机容量")
    if row.availability_status != "AVAILABLE":
        raise _Check("unknown", "当前主机容量未确认")


def _check_shape(plan, shapes):
    matches = [shape for shape in shapes if shape.shape == plan.shape]
    if len(matches) != 1:
        raise _Check("unknown", "隔间规格清单未确认所选规格")
    shape = matches[0]
    cpu, ram = shape.ocpu_options, shape.memory_options
    if not shape.is_flexible or cpu is None or ram is None:
        raise _Check("unknown", "规格清单未返回弹性范围")
    if not (_within(plan.ocpus, cpu.min, cpu.max)
            and _within(plan.memory_gb, ram.min_in_g_bs, ram.max_in_g_bs)
            and _within(plan.memory_gb / plan.ocpus, ram.min_per_ocpu_in_gbs, ram.max_per_ocpu_in_gbs)):
        raise _Check("unavailable", "所选 OCPU 和内存超出所选 AD 规格范围")


def _probe(oci, reader, compartment, plan_ids):
    domains = {_PLANS[key].domain for key in plan_ids}
    if len(domains) != 1:
        raise ValueError("A preview must use one availability domain")
    selected = domains.pop()
    try:
        domain = _availability_domains(oci, reader).get(selected)
        if domain is None:
            raise _Check("unavailable", "当前 OCI 可用域列表未确认 " + selected)
    except _Check as error:
        return None, dict.fromkeys(plan_ids, (error.status, error.reason))
    compute = oci.core.ComputeClient(reader, **_client_options(oci))
    limits = {(service, name) for plan_id in plan_ids for service, name, _ in _PLANS[plan_id].limits + BOOT_LIMITS}
    results = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        listing = None
        if any(plan_id not in LEGACY_IDS for plan_id in plan_ids):
            listing = pool.submit(_list_shapes, oci, compute, compartment, domain)
        capacity = {key: pool.submit(_capacity, oci, compute, compartment, domain, _PLANS[key]) for key in plan_ids}
        quotas = {(service, name): pool.submit(_quota, oci, reader, compartment, domain, service, name)
                  for service, name in limits}
        for plan_id in plan_ids:
            plan = _PLANS[plan_id]
            notes, errors = [], []
            if plan_id not in LEGACY_IDS:
                try:
                    shapes = listing.result()
                except _Check as error:
                    if error.status == "permission":
                        # The existing scoped signer cannot list shapes. Exact capacity and
                        # compatibility with its fixed image are still required independently.
                        notes.append("规格：隔间目录读取受限，按精确容量与固定镜像核验")
                    else:
                        errors.append(error)
                        notes.append("规格：" + error.reason)
                else:
                    try:
                        _check_shape(plan, shapes)
                    except _Check as error:
                        errors.append(error)
                        notes.append("规格：" + error.reason)
            try:
                capacity[plan_id].result()
            except _Check as error:
                errors.append(error)
                notes.append("容量：" + error.reason)
            else:
                notes.append("容量：本轮报告可用")
            quota_errors = []
            for service, name, needed in plan.limits + BOOT_LIMITS:
                try:
                    if quotas[service, name].result() < needed:
                        resource = "计算" if service == "compute" else "启动盘"
                        raise _Check("unavailable", resource + "服务配额不足")
                except _Check as error:
                    quota_errors.append(error)
            quota_error = next((error for error in quota_errors if error.status == "unavailable"),
                               quota_errors[0] if quota_errors else None)
            if quota_error:
                errors.append(quota_error)
                notes.append("配额：" + quota_error.reason)
            else:
                notes.append("配额：本轮满足")
            results[plan_id] = (errors[0].status if errors else "ready", "；".join(notes))
    return domain, results


def _network(oci, writer, domain):
    credentials, compartment, subnet, _, _ = writer
    client = oci.core.VirtualNetworkClient(credentials, **_client_options(oci))
    data = _read(oci, "无法核验指定的私有子网", client.get_subnet, subnet)
    if (data.id != subnet or data.lifecycle_state != "AVAILABLE" or data.compartment_id != compartment
            or data.availability_domain not in (None, domain) or data.prohibit_public_ip_on_vnic is not True):
        raise _Check("unavailable", "登记的子网须为同一隔间、覆盖所选 AD 的可用私有子网")


def _image(oci, compute, plan_id, images):
    image_id = images.get(plan_id)
    if image_id is None:
        raise _Check("permission", "本机尚未登记该规格的固定镜像")
    image = _read(oci, "无法核验指定的 OCI 镜像", compute.get_image, image_id)
    if (image.id != image_id or image.lifecycle_state != "AVAILABLE" or type(image.size_in_mbs) is not int
            or not 0 < image.size_in_mbs <= BOOT_GB * 1024):
        raise _Check("unavailable", "登记的 OCI 镜像不可用或超出 50 GB 启动盘配置")
    plan = _PLANS[plan_id]
    compatibility = _read(oci, "无法确认固定镜像与规格的兼容性",
                          compute.get_image_shape_compatibility_entry, image_id, plan.shape)
    if compatibility.image_id != image_id or compatibility.shape != plan.shape:
        raise _Check("unknown", "镜像兼容性回读未匹配登记规格")
    if plan.flex:
        ocpus, memory = plan.flex
        cpu = compatibility.ocpu_constraints
        ram = compatibility.memory_constraints
        if ((cpu and not _within(ocpus, cpu.min, cpu.max))
                or (ram and not _within(memory, ram.min_in_gbs, ram.max_in_gbs))):
            raise _Check("unavailable", "固定镜像的 CPU 或内存约束与所选规格不兼容")
    return image_id


def _within(value, low, high):
    return (low is None or value >= low) and (high is None or value <= high)


def _sdk_options(oci, reader, writer=None, *, plan_id=None):
    plan_ids = tuple(FAST_PLANS) if plan_id is None else (plan_id,)
    if plan_id is not None and plan_id not in _PLANS:
        raise ValueError("Invalid OCI preview preset")
    try:
        if writer is None:
            writer = _writer(oci, reader)
    except _Check as error:
        return [_row(plan_id, error.status, f"提交：{error.reason}。专用隔间容量和配额尚未查询")
                for plan_id in plan_ids]

    credentials, compartment, _, images, _ = writer
    domain, probes = _probe(oci, reader, compartment, plan_ids)
    candidates = [key for key in probes if key in images]
    scope_error = None
    image_errors = {}
    if candidates and domain is not None:
        try:
            _network(oci, writer, domain)
        except _Check as error:
            scope_error = error
        else:
            compute = oci.core.ComputeClient(credentials, **_client_options(oci))
            with ThreadPoolExecutor(max_workers=6) as pool:
                pending = {key: pool.submit(_image, oci, compute, key, images) for key in candidates}
                for key, request in pending.items():
                    try:
                        request.result()
                    except _Check as error:
                        image_errors[key] = error

    rows = []
    for key, (status, reason) in probes.items():
        if key not in images:
            status, suffix = "permission", "提交：专用范围尚未登记该固定镜像"
        elif domain is None:
            suffix = "提交：预检未通过"
        elif error := scope_error or image_errors.get(key):
            status, suffix = error.status, "提交：" + error.reason
        elif status != "ready":
            suffix = "固定子网与镜像已核验；提交：预检未通过"
        else:
            suffix = "提交：固定子网和镜像已核验，须由面板确认；分配及写入授权以 OCI 响应为准"
        rows.append(_row(key, status, reason + "；" + suffix))
    return rows


def _sdk_launch(oci, reader, confirmed_plan, job_id, writer=None, capture=None):
    try:
        plan_id, job_hex = _launch_arguments(confirmed_plan, job_id)
    except (ValueError, TypeError, AttributeError):
        return _result(False, "OCI 申请缺少有效的预设确认或作业编号")
    plan = _PLANS[plan_id]
    name = f"owner-vm-{job_hex}"
    tags = {"owner-job": job_id, "owner-plan": plan_id}
    try:
        if writer is None:
            writer = _writer(oci, reader)
        credentials, compartment, subnet, images, key = writer
        if plan_id not in images:
            return _result(False, "专用范围尚未登记该固定镜像")
        read_compute = oci.core.ComputeClient(reader, **_client_options(oci))
        instances = _read(oci, "无法核对同一作业是否已有实例", oci.pagination.list_call_get_all_results,
                          read_compute.list_instances, compartment)
        existing = [instance for instance in instances if instance.display_name == name
                    or (instance.freeform_tags or {}).get("owner-job") == job_id]
        if existing:
            if len(existing) == 1 and _same_instance(existing[0], name, tags, plan, compartment, images[plan_id]):
                return _result(True, "该作业已有 OCI 实例。启动状态请在控制台查看")
            return _result(False, UNKNOWN)
        domain, probes = _probe(oci, reader, compartment, (plan_id,))
        status, reason = probes[plan_id]
        if status != "ready":
            return _result(False, reason)
        _network(oci, writer, domain)
        compute = oci.core.ComputeClient(credentials, **_client_options(oci))
        image_id = _image(oci, compute, plan_id, images)
    except _Check as error:
        return _result(False, error.reason)

    models = oci.core.models
    details = models.LaunchInstanceDetails(
        compartment_id=compartment, availability_domain=domain, shape=plan.shape,
        display_name=name, freeform_tags=tags, metadata={"ssh_authorized_keys": key},
        create_vnic_details=models.CreateVnicDetails(subnet_id=subnet, assign_public_ip=False, assign_ipv6_ip=False),
        source_details=models.InstanceSourceViaImageDetails(
            image_id=image_id, boot_volume_size_in_gbs=BOOT_GB, boot_volume_vpus_per_gb=BOOT_VPUS_PER_GB),
    )
    if plan.flex:
        details.shape_config = models.LaunchInstanceShapeConfigDetails(ocpus=plan.flex[0], memory_in_gbs=plan.flex[1])
    try:
        response = compute.launch_instance(details, opc_retry_token=job_id, retry_strategy=oci.retry.NoneRetryStrategy())
        if response.status in (200, 201, 202) and _same_instance(response.data, name, tags, plan, compartment, image_id):
            result = _result(True, "OCI 已受理实例申请。启动状态请在控制台查看")
            if capture is not None:
                try:
                    receipt = capture(compute, response.data, image_id)
                except Exception:
                    receipt = None
                if receipt is not None:
                    result["ociLaunchReceipt"] = receipt
            return result
    except oci.exceptions.ServiceError as error:
        if error.status in (401, 403, 404):
            return _result(False, "OCI 拒绝申请。请核对专用写入权限和登记资源")
        if error.status == 400:
            return _result(False, "OCI 拒绝申请。请核对规格、服务配额和固定配置")
    except Exception:
        pass
    return _result(False, UNKNOWN)


def _same_instance(instance, name, tags, plan, compartment, image_id):
    shape = instance.shape_config
    source_image = getattr(getattr(instance, "source_details", None), "image_id", None)
    reported_image = getattr(instance, "image_id", None)
    return (bool(instance.id) and instance.display_name == name and instance.shape == plan.shape
            and instance.compartment_id == compartment and (instance.availability_domain or "").rsplit(":", 1)[-1] == plan.domain
            and (source_image or reported_image) == image_id and reported_image in (None, image_id)
            and (not plan.flex or shape is not None and (shape.ocpus, shape.memory_in_gbs) == plan.flex)
            and all((instance.freeform_tags or {}).get(key) == value for key, value in tags.items())
            and instance.lifecycle_state in ("PROVISIONING", "STARTING", "RUNNING", "STOPPED"))


def _main():
    from oci_allowance import CONFIG_FILE, oci

    action, = sys.argv[1:]
    payload = json.load(sys.stdin)
    reader = dict(oci.config.from_file(CONFIG_FILE, READER), region=REGION)
    if action == "options":
        return _sdk_options(oci, reader, plan_id=payload.get("plan"))
    if action == "catalog":
        return _sdk_catalog(oci, reader)
    if action == "launch":
        return _sdk_launch(oci, reader, payload["plan"], payload["job"])
    raise ValueError("Invalid OCI worker action")


if __name__ == "__main__":
    try:
        print(json.dumps(_main(), ensure_ascii=True, allow_nan=False))
    except Exception:
        sys.exit("OCI worker operation did not return a result.")
