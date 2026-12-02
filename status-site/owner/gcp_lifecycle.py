"""Private launch receipts and verified release for panel-created GCE VMs."""

from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from hmac import compare_digest
import json
import os
from pathlib import Path
import sqlite3
import sys
from time import monotonic, sleep, time

import gcp_provision as provision


PREVIEW_SECONDS = 300
READ_TIMEOUT = 30
RELEASE_TIMEOUT = 35
RELEASE_PERMISSIONS = ("compute.instances.delete",)
PROJECT_PERMISSIONS = (*RELEASE_PERMISSIONS, "compute.instances.get", "compute.disks.get",
                       "compute.zoneOperations.get", "compute.zoneOperations.list")


class EvidenceError(Exception):
    """Private launch or dispatch evidence could not be read or committed."""


@dataclass(frozen=True)
class _Evidence:
    launch_id: str
    project: str
    plan_id: str
    instance_id: str
    disk_id: str
    insert_operation: str


@dataclass(frozen=True)
class _InsertBinding:
    project: str
    plan_id: str
    dispatch_started_at: str | None = None
    image_path: str | None = None


def _state_path():
    if sys.platform.startswith("linux"):
        directory = Path(os.environ["STATE_DIRECTORY"])
    else:
        directory = Path(os.environ["LOCALAPPDATA"]) / "CloudOpsWorker"
    if not directory.is_absolute():
        raise EvidenceError()
    return directory / "gcp-lifecycle.sqlite3"


@contextmanager
def _database(*, write=False):
    try:
        path = _state_path()
        if write:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
        elif not path.exists():
            yield None
            return
        with closing(sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"),
                                     uri=True, timeout=5)) as db, db:
            if write:
                db.execute("PRAGMA synchronous=FULL")
                db.execute("BEGIN IMMEDIATE")
                db.execute("""CREATE TABLE IF NOT EXISTS launches (
                    launch_id TEXT PRIMARY KEY, project TEXT NOT NULL, plan_id TEXT NOT NULL,
                    instance_id TEXT NOT NULL, disk_id TEXT NOT NULL, operation TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS releases (
                    launch_id TEXT PRIMARY KEY, request_id TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS inserts (
                    launch_id TEXT PRIMARY KEY, project TEXT NOT NULL, plan_id TEXT NOT NULL
                )""")
                db.execute("""CREATE TABLE IF NOT EXISTS insert_dispatches (
                    launch_id TEXT PRIMARY KEY, started_at TEXT NOT NULL, image_path TEXT NOT NULL
                )""")
            yield db
    except (KeyError, OSError, sqlite3.Error) as error:
        raise EvidenceError() from error


def load_evidence(launch_id):
    with _database() as db:
        row = (db.execute("SELECT * FROM launches WHERE launch_id=?", (launch_id,)).fetchone()
               if db is not None else None)
    return _Evidence(*row) if row else None


def save_evidence(launch_id, project, plan_id, instance_id, disk_id, operation):
    values = (launch_id, project, plan_id, instance_id, disk_id, operation)
    with _database(write=True) as db:
        db.execute("INSERT OR IGNORE INTO launches VALUES (?, ?, ?, ?, ?, ?)", values)
        if db.execute("SELECT * FROM launches WHERE launch_id=?", (launch_id,)).fetchone() != values:
            raise EvidenceError()


def insert_binding(launch_id):
    with _database() as db:
        if db is None:
            return None
        # Read the old claim and any new dispatch row in one snapshot across schema upgrades.
        db.execute("BEGIN")
        binding = db.execute("SELECT project, plan_id FROM inserts WHERE launch_id=?", (launch_id,)).fetchone()
        if binding is None:
            return None
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='insert_dispatches'").fetchone():
            dispatch = db.execute("SELECT started_at, image_path FROM insert_dispatches WHERE launch_id=?",
                                  (launch_id,)).fetchone()
            if dispatch is not None:
                return _InsertBinding(*binding, *dispatch)
        return _InsertBinding(*binding)


def claim_insert(launch_id, project, plan_id, image_path):
    with _database(write=True) as db:
        if db.execute("INSERT OR IGNORE INTO inserts VALUES (?, ?, ?)",
                      (launch_id, project, plan_id)).rowcount != 1:
            return None
        started_at = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO insert_dispatches VALUES (?, ?, ?)", (launch_id, started_at, image_path))
        return _InsertBinding(project, plan_id, started_at, image_path)


def _release_request(launch_id):
    with _database() as db:
        row = (db.execute("SELECT request_id FROM releases WHERE launch_id=?", (launch_id,)).fetchone()
               if db is not None else None)
    return row[0] if row else None


def _claim_release(launch_id, request_id):
    with _database(write=True) as db:
        return db.execute("INSERT OR IGNORE INTO releases VALUES (?, ?)", (launch_id, request_id)).rowcount == 1


def _result(status, summary, *, ok=False, **fields):
    return {"ok": ok, "status": status, "summary": summary, **fields}


def _error(error):
    if isinstance(error, provision._Check):
        return _result(error.status, str(error))
    if isinstance(error, provision._ControlError) or getattr(error, "status", None) in {401, 403}:
        return _result("permission", "Google 操作授权未就绪，或当前身份无权核对目标")
    if isinstance(error, EvidenceError):
        return _result("unknown", "无法读取或保存本地 Google 生命周期凭据，请核对原执行端")
    return _result("unknown", "暂时无法核对 Google 原实例及启动盘")


ERRORS = (EvidenceError, provision._Check, provision._ControlError, provision._ApiError,
          *provision.LOCAL_ERRORS)


def _binding(plan, launch_id, inventory):
    profile, launch_id, name = provision._job(plan, launch_id)
    project = provision._local_project(inventory)
    evidence = load_evidence(launch_id)
    if evidence is None:
        raise provision._Check("no_evidence", "原执行端没有启动盘归属凭据，请核对原申请与云端操作记录")
    if (evidence.project != project or evidence.plan_id != profile.id
            or not provision._numeric_id(evidence.instance_id) or not provision._numeric_id(evidence.disk_id)
            or not provision.RESOURCE_NAME.fullmatch(evidence.insert_operation)):
        raise provision._Check("unsafe", "本地申请凭据与当前项目或申请计划不匹配")
    return profile, name, evidence, f"{provision._project_path(project)}/zones/{profile.zone}"


def _target_paths(zone, evidence):
    return f"{zone}/instances/{evidence.instance_id}", f"{zone}/disks/{evidence.disk_id}"


def _owned_pair(session, profile, name, evidence, zone, deadline):
    vm_path, disk_path = _target_paths(zone, evidence)
    vm = provision._instance(session, vm_path, deadline)
    disk = provision._optional_get(session, disk_path, deadline, provision.DISK_FIELDS)
    if vm is None or disk is None:
        raise provision._Check("not_observed", "找不到原实例或原启动盘，需核对现存资源及历史操作")
    named_vm = f"{zone}/instances/{name}"
    named_disk = f"{zone}/disks/{name}"
    if (vm.get("id") != evidence.instance_id or vm.get("name") != name
            or provision._path(vm.get("selfLink")) not in {named_vm, vm_path}
            or provision._path(vm.get("zone")) != zone
            or provision._path(vm.get("machineType")) != f"{zone}/machineTypes/{profile.machine}"
            or vm.get("labels") != {"owner-job": evidence.launch_id, "owner-plan": profile.id}):
        raise provision._Check("unsafe", "实例身份或配置已变更，需人工核对")
    disks = vm.get("disks")
    if not isinstance(disks, list) or len(disks) != 1 or not isinstance(disks[0], dict):
        raise provision._Check("unsafe", "当前磁盘附件并非唯一原启动盘，需人工核对")
    attachment = disks[0]
    if (attachment.get("boot") is not True or attachment.get("autoDelete") is not True
            or attachment.get("type") != "PERSISTENT" or attachment.get("mode") != "READ_WRITE"
            or provision._path(attachment.get("source")) not in {named_disk, disk_path}
            or disk.get("id") != evidence.disk_id or disk.get("name") != name
            or provision._path(disk.get("selfLink")) not in {named_disk, disk_path}
            or provision._path(disk.get("zone")) != zone
            or disk.get("description") != f"owner-job:{evidence.launch_id}"
            or disk.get("lastDetachTimestamp") not in (None, "")
            or disk.get("status") != "READY" or provision._path(disk.get("type")) != f"{zone}/diskTypes/{profile.disk_type}"
            or not isinstance(disk.get("users"), list) or len(disk["users"]) != 1
            or provision._path(disk["users"][0]) not in {named_vm, vm_path}):
        raise provision._Check("unsafe", "原启动盘身份、自动删除设置或专属附件状态无法确认")
    return vm


def _resource_permissions(session, zone, name, deadline):
    iam = provision._read(session, deadline, "原实例回收权限",
                          f"{provision.COMPUTE}{zone}/instances/{name}/testIamPermissions",
                          method="POST", json={"permissions": list(RELEASE_PERMISSIONS)})
    provision._permissions(iam, RELEASE_PERMISSIONS, "原实例删除权限")


def permissions(inventory):
    """Read-only project capability hint. The instance IAM check is still required."""
    try:
        project = provision._local_project(inventory)
        with provision._session(project) as session:
            response = provision._read(
                session, monotonic() + READ_TIMEOUT, "项目回收权限",
                f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}:testIamPermissions",
                method="POST", json={"permissions": list(PROJECT_PERMISSIONS)},
                headers=None if sys.platform.startswith("linux") else {"X-Goog-User-Project": None},
            )
        provision._permissions(response, PROJECT_PERMISSIONS, "项目回收及核对权限")
    except ERRORS as error:
        return _error(error)
    return _result("granted", "当前身份具有项目级回收与核对权限；原实例仍需单独核对", ok=True)


def _preview(evidence, expires):
    binding = json.dumps([evidence.launch_id, evidence.project, evidence.plan_id, evidence.instance_id,
                          evidence.disk_id, evidence.insert_operation, expires], separators=(",", ":"))
    return {"token": sha256(binding.encode("ascii")).hexdigest(), "expiresAt": expires}


def _valid_preview(preview, evidence):
    if not isinstance(preview, dict) or set(preview) != {"token", "expiresAt"}:
        return False
    expires, token = preview["expiresAt"], preview["token"]
    now = int(time())
    return (type(expires) is int and now < expires <= now + PREVIEW_SECONDS
            and isinstance(token, str) and token.isascii()
            and compare_digest(token, _preview(evidence, expires)["token"]))


def _check_release(session, profile, name, evidence, zone, deadline, attachments_frozen):
    _resource_permissions(session, zone, name, deadline)
    vm = _owned_pair(session, profile, name, evidence, zone, deadline)
    if vm.get("status") not in {"RUNNING", "TERMINATED"} or vm.get("deletionProtection") not in (False, None):
        raise provision._Check("unsafe", "实例正在变更或启用了删除保护，需人工核对")
    if attachments_frozen is not True:
        raise provision._Check("guard_required", "原实例与启动盘已核对，但尚未确认回收期间的磁盘附件独占管理")


def _operation_state(operation, evidence, name, zone, request_id):
    vm_path, _ = _target_paths(zone, evidence)
    if (not isinstance(operation.get("name"), str) or not provision.RESOURCE_NAME.fullmatch(operation["name"])
            or operation.get("clientOperationId") != request_id or operation.get("operationType") != "delete"
            or operation.get("targetId") != evidence.instance_id or provision._path(operation.get("zone")) != zone
            or provision._path(operation.get("targetLink")) not in {vm_path, f"{zone}/instances/{name}"}):
        return "mismatch"
    if operation.get("status") == "DONE":
        return "failed" if operation.get("error") or operation.get("httpErrorStatusCode") else "done"
    return "pending" if operation.get("status") in {"PENDING", "RUNNING"} else "mismatch"


def _presence(session, path, expected, deadline):
    try:
        resource = provision._optional_get(session, path, deadline, "id")
    except provision._ApiError:
        return "unknown"
    if resource is None:
        return "absent"
    return "present" if resource.get("id") == expected else "mismatch"


def _observe_release(session, name, evidence, zone, request_id, deadline, operation=None, *, wait=False):
    vm_path, disk_path = _target_paths(zone, evidence)
    state = "unknown"
    while True:
        if state not in {"done", "failed", "mismatch"}:
            try:
                if operation is None:
                    operation = provision._prior_operation(session, zone, request_id, deadline, provision.OP_FIELDS)
                else:
                    state = _operation_state(operation, evidence, name, zone, request_id)
                    if state == "pending":
                        operation = provision._request(
                            session, "GET", f"{provision.COMPUTE}{zone}/operations/{operation['name']}",
                            deadline, params={"fields": provision.OP_FIELDS},
                        )
                if operation is not None:
                    state = _operation_state(operation, evidence, name, zone, request_id)
            except (provision._ApiError, provision._Check):
                # An unreadable operation does not establish whether either resource remains.
                pass
        vm = _presence(session, vm_path, evidence.instance_id, deadline)
        disk = _presence(session, disk_path, evidence.disk_id, deadline)
        fields = {"instance": vm, "bootDisk": disk, "operation": state}
        if state in {"failed", "mismatch"} or "mismatch" in {vm, disk}:
            return _result("verify_required", "回收操作报错或归属回读不一致，请核对实例和启动盘", **fields)
        if vm == disk == "absent":
            return _result("deleted", "原 Google 实例和原启动盘均已回读确认不存在", ok=True, **fields)
        remaining = deadline - monotonic()
        if not wait or remaining <= 3:
            if vm == "absent" and disk == "present":
                return _result("disk_remaining", "原实例已不存在，原启动盘仍在，请人工核对", **fields)
            return _result("unknown", "回收结果待核对，可刷新原实例和启动盘状态", **fields)
        sleep(min(2, remaining - 3))


def inspect(plan, launch_id, inventory, *, attachments_frozen=False):
    """Read-only release preview or reconciliation of a previously claimed release."""
    try:
        profile, name, evidence, zone = _binding(plan, launch_id, inventory)
        request_id = _release_request(evidence.launch_id)
        with provision._session(evidence.project) as session:
            deadline = monotonic() + READ_TIMEOUT
            if request_id is not None:
                return _observe_release(session, name, evidence, zone, request_id, deadline)
            _check_release(session, profile, name, evidence, zone, deadline, attachments_frozen)
            return _result("ready", "可确认删除原实例及其唯一自动删除启动盘", ok=True,
                           releasePreview=_preview(evidence, int(time()) + PREVIEW_SECONDS))
    except ERRORS as error:
        return _error(error)


def release(plan, launch_id, inventory, *, preview, release_job_id, attachments_frozen=False):
    """Claim at most one DELETE after trusted worker confirmation, then read back both IDs."""
    try:
        profile, name, evidence, zone = _binding(plan, launch_id, inventory)
        previous_request = _release_request(evidence.launch_id)
        with provision._session(evidence.project) as session:
            deadline = monotonic() + READ_TIMEOUT
            if previous_request is not None:
                return _observe_release(session, name, evidence, zone, previous_request, deadline)
            if not _valid_preview(preview, evidence):
                return _result("confirmation_required", "需要本次申请的有效回收预览与明确确认")
            _, request_id, _ = provision._job(plan, release_job_id)
            if request_id == evidence.launch_id:
                return _result("confirmation_required", "回收确认必须使用独立任务 UUID")
            _check_release(session, profile, name, evidence, zone, deadline, attachments_frozen)
            if not _valid_preview(preview, evidence):
                return _result("confirmation_required", "回收预览已过期，请重新核对并确认")
            if not _claim_release(evidence.launch_id, request_id):
                return _observe_release(session, name, evidence, zone,
                                        _release_request(evidence.launch_id), deadline)
            vm_path, _ = _target_paths(zone, evidence)
            operation = None
            try:
                operation = provision._request(
                    session, "DELETE", provision.COMPUTE + vm_path, monotonic() + 10,
                    params={"requestId": request_id, "fields": provision.OP_FIELDS},
                )
            except provision._ApiError as error:
                # Keep the attempt even if the response never arrived. Read back, never resend.
                if error.status in {400, 401, 403, 405, 412}:
                    observed = _observe_release(session, name, evidence, zone, request_id,
                                                monotonic() + READ_TIMEOUT)
                    return _result("rejected", "Google 拒绝了回收请求，请核对授权、原实例和启动盘",
                                   instance=observed["instance"], bootDisk=observed["bootDisk"],
                                   operation=observed["operation"])
            return _observe_release(session, name, evidence, zone, request_id,
                                    monotonic() + RELEASE_TIMEOUT, operation, wait=True)
    except ERRORS as error:
        return _error(error)


def launch_status(plan, launch_id, inventory):
    """Reconcile a launch via its original insert operation. Never submit an insert."""
    try:
        profile, launch_id, name = provision._job(plan, launch_id)
        project = provision._local_project(inventory)
        zone = f"{provision._project_path(project)}/zones/{profile.zone}"
        with provision._session(project) as session:
            deadline = monotonic() + READ_TIMEOUT
            if load_evidence(launch_id) is None:
                binding = insert_binding(launch_id)
                if binding is None or (binding.project, binding.plan_id) != (project, profile.id):
                    return _result("no_evidence", "原执行端没有本轮 Google 插入提交凭据")
                if not binding.dispatch_started_at or not provision._public_image(binding.image_path, profile.arm):
                    return _result("no_evidence", "原申请缺少提交时间或精确启动镜像凭据，需核对云端记录")
                operation = provision._prior_operation(session, zone, launch_id, deadline)
                if operation is None:
                    return _result("not_observed", "尚未找到与原申请匹配的 Google 创建操作")
                body = provision._instance_body(provision._project_path(project), zone, binding.image_path, name,
                                                launch_id, profile)
                instance_id, disk_id, operation_name = provision._collect_launch(
                    session, operation, zone, f"{zone}/instances/{name}", launch_id, body, profile,
                    deadline, dispatch_started_at=binding.dispatch_started_at,
                )
                save_evidence(launch_id, project, profile.id, instance_id, disk_id, operation_name)
            else:
                profile, name, evidence, zone = _binding(plan, launch_id, inventory)
                vm = _owned_pair(session, profile, name, evidence, zone, deadline)
                if not provision._running_ip(vm):
                    return _result("unavailable", "原实例和启动盘仍在，当前未确认实例运行")
    except ERRORS as error:
        return _error(error)
    return _result("running", "原 Google 实例已运行，启动盘已就绪；SSH 待核验", ok=True)


def private_connection(plan, launch_id, inventory):
    """Owner-local handoff data only. Never serialize this into queue reports."""
    try:
        profile, name, evidence, zone = _binding(plan, launch_id, inventory)
        with provision._session(evidence.project) as session:
            vm = _owned_pair(session, profile, name, evidence, zone, monotonic() + READ_TIMEOUT)
            ip = provision._running_ip(vm)
            nics = vm.get("networkInterfaces", [])
            network, subnet = provision._network_paths(provision._project_path(evidence.project), profile.region)
            if (not ip or len(nics) != 1 or provision._path(nics[0].get("network")) != network
                    or provision._path(nics[0].get("subnetwork")) != subnet
                    or nics[0].get("accessConfigs") or nics[0].get("ipv6AccessConfigs")):
                return _result("unavailable", "未确认原实例运行及内网地址")
    except ERRORS as error:
        return _error(error)
    return _result("prerequisites_required", "内网实例已运行，IAP 防火墙、授权与访客登录仍待核验",
                   ok=True, project=evidence.project, zone=profile.zone, instance=name, internalIp=ip,
                   transport="iap-oslogin")
