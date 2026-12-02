"""Execute owner-queued Compute Engine power actions from the Windows worker."""

import re
import subprocess
import sys
from time import monotonic, sleep
from urllib.parse import urlsplit
from uuid import UUID

from cloud_inventory import GCP_MCP
from gcp_allowance import _ops_token


COMPUTE = "https://compute.googleapis.com"
ACTION_TIMEOUT = 30
POLL_INTERVAL = 2
RESOURCE_NAME = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
PROJECT_ID = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")
INSTANCE_ID = re.compile(r"[1-9][0-9]{0,19}")
TRANSIENT = {None, 408, 409, 429, 500, 502, 503, 504}
UNCONFIRMED = "操作结果暂未确认，请使用同一任务重试"
ACTIONS = {
    "gcp-start": ("start", "TERMINATED", "RUNNING", {"PENDING", "PROVISIONING", "STAGING"}, "启动", "已运行"),
    "gcp-stop": ("stop", "RUNNING", "TERMINATED", {"PENDING_STOP", "STOPPING"}, "停止", "已停止"),
}


class _ControlError(Exception):
    """A short message safe to return to the owner panel."""


class _ApiError(Exception):
    def __init__(self, status=None):
        self.status = status


def _project(job, inventory):
    if job.get("account") != "gcp-main":
        raise _ControlError("任务账号不在 Google 控制范围内")
    accounts = [account for account in inventory.get("accounts", [])
                if isinstance(account, dict) and account.get("id") == job["account"]]
    if len(accounts) != 1 or accounts[0].get("type") != "gcp" or accounts[0].get("gcloudOps") is not True:
        raise _ControlError("本机清单未启用该 Google 账号的启停")
    project = accounts[0].get("project")
    if not isinstance(project, str) or not PROJECT_ID.fullmatch(project):
        raise _ControlError("本机 Google 项目配置无效")
    return project


def _target(job):
    name, zone, expected = (job.get(key) for key in ("name", "zone", "expectedId"))
    if any(not isinstance(part, str) or not RESOURCE_NAME.fullmatch(part) for part in (name, zone)):
        raise _ControlError("实例名称或可用区无效")
    if not isinstance(expected, str) or not INSTANCE_ID.fullmatch(expected) or int(expected) >= 2**64:
        raise _ControlError("缺少有效的实例 ID，请刷新实例清单")
    try:
        request_id = UUID(job["id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise _ControlError("任务 UUID 无效") from None
    if request_id.int == 0:
        raise _ControlError("任务 UUID 无效")
    return name, zone, expected, str(request_id)


def _session(project):
    if sys.platform.startswith("linux"):
        from contextlib import contextmanager
        from google_auth import AuthorizationRequired, session
        from google.auth.exceptions import GoogleAuthError
        from requests import RequestException

        @contextmanager
        def phoenix_session():
            try:
                with session(project) as http:
                    yield http
            except AuthorizationRequired:
                raise _ControlError("A1 的 Google 操作授权未就绪") from None
            except (GoogleAuthError, RequestException):
                raise _ControlError("A1 暂时无法取得 Google 操作授权") from None

        return phoenix_session()

    if GCP_MCP not in sys.path:
        sys.path.insert(0, GCP_MCP)
    from server import requests

    try:
        token = _ops_token(project)
    except (OSError, subprocess.SubprocessError):
        token = None
    if not token:
        raise _ControlError("本机 Google 操作授权暂不可用")
    session = requests.Session()
    session.headers.update(Authorization=f"Bearer {token}", **{"X-Goog-User-Project": project})
    # Keep the explicit bearer authorization when requests prepares the request.
    session.auth = lambda request: request
    return session


def _path(url):
    if not isinstance(url, str):
        return None
    try:
        path = urlsplit(url).path
    except ValueError:
        return None
    if path.startswith("/compute/beta/"):
        return path.replace("/compute/beta/", "/compute/v1/", 1)
    return path


def _request(session, method, path, deadline, **params):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise _ApiError()
    try:
        response = session.request(
            method, COMPUTE + path, params=params,
            timeout=(min(3, remaining), min(6, remaining)), allow_redirects=False,
        )
    except OSError:
        raise _ApiError() from None
    if response.status_code != 200:
        raise _ApiError(response.status_code)
    try:
        data = response.json()
    except ValueError:
        raise _ApiError() from None
    if not isinstance(data, dict):
        raise _ApiError()
    return data


def _instance(session, zone_path, name, expected, deadline):
    path = f"{zone_path}/instances/{expected}"
    try:
        vm = _request(session, "GET", path, deadline, fields="id,name,zone,selfLink,status,disks(type)")
    except _ApiError as error:
        if error.status == 404:
            raise _ControlError("该项目和可用区中找不到此实例 ID，请刷新实例清单") from None
        raise
    links = {path, f"{zone_path}/instances/{name}"}
    if (vm.get("id") != expected or vm.get("name") != name or _path(vm.get("zone")) != zone_path
            or _path(vm.get("selfLink")) not in links):
        raise _ControlError("实例 ID、名称或位置已变化，请刷新实例清单")
    return vm


def _pause(deadline):
    remaining = max(0, deadline - monotonic())
    if remaining:
        sleep(min(POLL_INTERVAL, remaining))


def _wait_instance(session, zone_path, name, expected, state, deadline):
    while monotonic() < deadline:
        try:
            vm = _instance(session, zone_path, name, expected, deadline)
        except _ApiError as error:
            if error.status not in TRANSIENT:
                raise
        else:
            if vm.get("status") == state:
                return
        _pause(deadline)
    raise _ControlError(UNCONFIRMED)


def _wait_operation(session, operation, zone_path, name, expected, request_id, deadline, verb):
    targets = {f"{zone_path}/instances/{name}", f"{zone_path}/instances/{expected}"}
    operation_name = operation.get("name")
    if not isinstance(operation_name, str) or not RESOURCE_NAME.fullmatch(operation_name):
        raise _ControlError(UNCONFIRMED)
    while True:
        if (operation.get("targetId") != expected or operation.get("clientOperationId") != request_id
                or operation.get("name") != operation_name or _path(operation.get("targetLink")) not in targets):
            raise _ControlError("Google 返回的操作对象与任务不匹配")
        if operation.get("status") == "DONE":
            if (operation.get("error") or {}).get("errors") or operation.get("httpErrorStatusCode"):
                raise _ControlError(f"Google 报告实例{verb}失败")
            return
        if operation.get("status") not in {"PENDING", "RUNNING"}:
            raise _ControlError(UNCONFIRMED)
        _pause(deadline)
        if monotonic() >= deadline:
            raise _ControlError(UNCONFIRMED)
        try:
            operation = _request(session, "GET", f"{zone_path}/operations/{operation_name}", deadline,
                                 fields="name,targetId,targetLink,clientOperationId,status,error,httpErrorStatusCode")
        except _ApiError as error:
            if error.status in TRANSIENT or error.status in {403, 404}:
                # The instance GET can still confirm the result if operations are unreadable.
                return
            raise


def _execute(session, action, target, project):
    method, source, desired, transitioning, verb, complete = action
    name, zone, expected, request_id = target
    zone_path = f"/compute/v1/projects/{project}/zones/{zone}"
    deadline = monotonic() + ACTION_TIMEOUT
    for attempt in range(2):
        vm = _instance(session, zone_path, name, expected, deadline)
        state = vm.get("status")
        if state == desired:
            return f"Google 实例{complete}"
        if state in transitioning:
            break
        if state != source:
            raise _ControlError("实例当前状态不支持此操作，请刷新后重试")

        path = f"{zone_path}/instances/{expected}/{method}"
        params = {"requestId": request_id}
        if method == "stop" and any(disk.get("type") == "SCRATCH" for disk in vm.get("disks", [])):
            # Local SSD preservation uses Google's preview stop endpoint.
            path = path.replace("/compute/v1/", "/compute/beta/", 1)
            params["discardLocalSsd"] = "false"
        try:
            # Use the immutable ID for both GET and POST so a same-name replacement
            # cannot become the target between the two requests.
            operation = _request(session, "POST", path, deadline, **params)
        except _ApiError as error:
            if error.status not in TRANSIENT:
                raise
            if attempt == 0:
                _pause(deadline)
                continue
        else:
            _wait_operation(session, operation, zone_path, name, expected, request_id, deadline, verb)
        break

    _wait_instance(session, zone_path, name, expected, desired, deadline)
    return f"Google 实例{complete}"


def execute(job, inventory):
    """Return the result of a queued Google power action without exposing API errors."""
    try:
        if not isinstance(job, dict) or not isinstance(inventory, dict):
            raise _ControlError("Google 任务或本机清单无效")
        kind = job.get("kind")
        if not isinstance(kind, str) or kind not in ACTIONS:
            raise _ControlError("Google 任务类型无效")
        project = _project(job, inventory)
        target = _target(job)
        with _session(project) as session:
            summary = _execute(session, ACTIONS[kind], target, project)
    except _ControlError as error:
        return {"ok": False, "summary": str(error)}
    except _ApiError as error:
        if error.status == 401:
            summary = "本机 Google 操作授权已失效"
        elif error.status == 403:
            summary = "Google 拒绝此操作，请核对项目权限和 API 状态"
        elif error.status in TRANSIENT:
            summary = UNCONFIRMED
        elif error.status == 404:
            summary = "Google 找不到该操作的目标，请刷新实例清单"
        else:
            summary = "Google 未接受此操作，请在控制台核对实例状态"
        return {"ok": False, "summary": summary}
    except (ImportError, OSError, AttributeError, TypeError, ValueError):
        return {"ok": False, "summary": "Google 启停暂不可用，请核对本机配置后重试"}
    return {"ok": True, "summary": summary}
