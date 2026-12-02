"""Provision named runtimes for the owner panel's existing Colab account."""

from contextlib import contextmanager, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from urllib.parse import urljoin, urlsplit
from uuid import UUID, uuid4


CLI_PYTHON = Path(os.environ.get("CLOUDOPS_COLAB_PYTHON", sys.executable))
HERE = Path(__file__).resolve()
MODELS = {
    "cpu": ("CPU", None),
    "t4": ("T4", "gpu"),
    "l4": ("L4", "gpu"),
    "a100": ("A100", "gpu"),
    "g4": ("G4", "gpu"),
    "h100": ("H100", "gpu"),
    "v5e1": ("V5E1", "tpu"),
    "v6e1": ("V6E1", "tpu"),
}
OPTION_FIELDS = {"id", "label", "detail", "cost", "status", "reason"}
STATUSES = {"ready", "unknown", "unavailable", "permission"}
ENDPOINT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}")
MANUAL = "可在 Colab 笔记本的「运行时 → 管理会话」核对或释放。"
UNCONFIRMED = "Colab 操作结果未确认。" + MANUAL
READ_TIMEOUT = (2, 3)
ASSIGN_TIMEOUT = (2, 25)
READBACK_DELAYS = (0, 1, 3)
# A1 allows 130 seconds for the job. Windows needs time to return its queue
# receipt within the 180-second scheduled-task limit after a long poll.
OPERATION_TIMEOUT = 95
REJECTED_STATUSES = {400, 401, 403, 412, 429}
PUBLIC_HTTP_STATUSES = REJECTED_STATUSES | {404, 408, 409, 500, 502, 503, 504}


def _result(ok, summary):
    return {"ok": ok, "summary": summary}


def _uuid(value):
    if type(value) is not str or len(value) != 36:
        return None
    try:
        parsed = UUID(value)
    except ValueError:
        return None
    return str(parsed) if parsed.int and value.lower() == str(parsed) else None


def _valid_plan(plan):
    return (isinstance(plan, dict) and plan.keys() == OPTION_FIELDS
            and all(type(plan[key]) is str for key in OPTION_FIELDS - {"reason"})
            and (plan["reason"] is None or type(plan["reason"]) is str)
            and plan["id"] in MODELS and plan["status"] in STATUSES)


def _invoke(action, *args):
    try:
        linux = sys.platform.startswith("linux")
        executable = sys.executable if linux else str(CLI_PYTHON)
        flags = [] if linux else ["-I"]
        child = subprocess.run(
            [executable, *flags, "-B", str(HERE), action, *args],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=HERE.parent if linux else CLI_PYTHON.parent,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=22 if action == "options" else OPERATION_TIMEOUT, check=True,
        )
        payload = json.loads(child.stdout)
        return payload if isinstance(payload, dict) else {}
    except subprocess.TimeoutExpired:
        if action != "options":
            return _result(False, "Colab 执行超过本地等待上限，结果未确认。" + MANUAL)
        return {}
    except (OSError, ValueError, subprocess.SubprocessError):
        return {}


def _number(value):
    return type(value) in (float, int) and abs(value) < 1e100 and math.isfinite(value)


def _availability(metrics, model):
    if metrics.get("status") == "permission":
        return "permission", "本机现有 Colab OAuth 授权不可用"
    if metrics.get("status") != "ok" or not _number(metrics.get("balance")):
        return "unknown", "未能读取当前授权余额和资格"
    if metrics["balance"] <= 0:
        return "unavailable", "付费算力点余额不足"
    label, kind = MODELS[model]
    if kind is None:
        return "unknown", "接口未单列标准 CPU 的账号资格"
    eligible = metrics.get(kind)
    if eligible is None:
        return "unknown", "接口未返回此类加速器的账号资格"
    if label not in eligible:
        return "unavailable", "当前账号的申请资格列表未包含该加速器"
    return "ready", ""


def options(inventory):
    """Read the account used by the existing single-account panel."""
    metrics = _invoke("options")
    balance, rate = metrics.get("balance"), metrics.get("rate")
    devices = metrics.get("devices")
    active = len(devices) if isinstance(devices, list) else None
    known_models = {label for label, _ in MODELS.values()}
    device_summary = "、".join(device for device in devices[:8]
                              if isinstance(device, str) and device in known_models) if active else ""
    detail = f"当前余额 {balance:g} CU" if _number(balance) else "当前余额未知"
    detail += f" · 活跃会话 {active} 个" if active is not None else " · 活跃会话未知"
    if device_summary:
        detail += f"（{device_summary}{'等' if active > 8 else ''}）"
    cost = "账号接口未提供所选机型单价"
    if _number(rate):
        cost += f" · 当前账号总消耗 {rate:g} CU/h"
    result = []
    for model, (label, _) in MODELS.items():
        status, reason = _availability(metrics, model)
        eligibility = " · 实时库存由 Colab 在提交时确认" if status == "ready" else ""
        result.append({"id": model, "label": label, "detail": detail + eligibility + " · " + MANUAL,
                       "cost": cost, "status": status, "reason": reason})
    return result


def _operate(action, plan, job_id):
    job_id = _uuid(job_id)
    if not job_id or not _valid_plan(plan):
        return _result(False, "Colab 机型选项或申请任务 UUID 无效")
    response = _invoke(action, plan["id"], job_id)
    if type(response.get("ok")) is bool and isinstance(response.get("summary"), str):
        return _result(response["ok"], response["summary"])
    return _result(False, UNCONFIRMED)


def launch(plan, job_id, inventory):
    """Submit once for this job, after a fresh eligibility and balance check."""
    return _operate("launch", plan, job_id)


def stop(plan, launch_job_id, inventory):
    """Release only the runtime recorded for the original launch job."""
    return _operate("stop", plan, launch_job_id)


class _Permission(Exception):
    pass


class _InvalidAssignment(ValueError):
    pass


def _bound_requests(session):
    """Apply the same allocation timeout on both executors, without redirects."""
    request = session.request

    def bounded(method, url, **kwargs):
        allocation = method == "POST" and urlsplit(url).path == "/tun/m/assign"
        # The CLI can supply a timeout from its environment. Use our budget.
        kwargs.update(timeout=ASSIGN_TIMEOUT if allocation else READ_TIMEOUT,
                      allow_redirects=False)
        return request(method, url, **kwargs)

    session.request = bounded


@contextmanager
def _client():
    if sys.platform.startswith("linux"):
        from colab_cli.client import Client, Prod
        from colab_query import _AuthorizationRequired, authorized_session

        try:
            with authorized_session(require_scopes=True) as (session, account):
                _bound_requests(session)
                yield Client(Prod(), session), account
        except _AuthorizationRequired:
            raise _Permission from None
        return

    from colab_cli.auth import KEYRING_SERVICE_NAME, KEYRING_USERNAME, PUBLIC_SCOPES
    from colab_cli.client import Client, Prod
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials
    from keyring.backends.Windows import WinVaultKeyring

    # Read the default Windows vault entry only. Avoid CLI login, legacy-token
    # migration, browser flows and credential writes, including on refresh.
    try:
        token = WinVaultKeyring().get_password(KEYRING_SERVICE_NAME, KEYRING_USERNAME)
        if not token:
            raise _Permission
        credentials = Credentials.from_authorized_user_info(json.loads(token), PUBLIC_SCOPES)
    except Exception:
        raise _Permission from None
    with AuthorizedSession(credentials, max_refresh_attempts=0, refresh_timeout=8) as session:
        _bound_requests(session)
        try:
            response = session.get("https://openidconnect.googleapis.com/v1/userinfo")
            if response.status_code in (401, 403):
                raise _Permission
            if response.status_code != 200:
                raise ValueError("Colab OAuth identity unavailable")
            subject = response.json().get("sub")
            if type(subject) is not str or not subject:
                raise _Permission
            yield Client(Prod(), session), hashlib.sha256(subject.encode()).hexdigest()
        except RefreshError:
            raise _Permission from None


def _usage(client):
    from colab_cli.client import TUN_ENDPOINT

    raw = client._issue_request(urljoin(client.colab_domain, f"{TUN_ENDPOINT}/ccu-info"), schema=dict)
    metrics = {"status": "ok"}
    for field, key in (("balance", "currentBalance"), ("rate", "consumptionRateHourly")):
        value = raw.get(key)
        metrics[field] = value if _number(value) else None
    for field, key in (("gpu", "eligibleGpus"), ("tpu", "eligibleTpus")):
        value = raw.get(key)
        metrics[field] = value if isinstance(value, list) and all(type(item) is str for item in value) else None
    return metrics


def _probe(client):
    metrics = _usage(client)
    try:
        metrics["devices"] = ["CPU" if row.accelerator.value == "NONE" else row.accelerator.value
                              for row in client.list_assignments()]
    except Exception:
        if sys.platform.startswith("linux"):
            raise
        metrics["devices"] = None
    return metrics


@contextmanager
def _ledger():
    from filelock import FileLock

    # The worker's per-user LocalAppData directory inherits its Windows ACL.
    # The database contains identity hashes and assignment references, never tokens.
    directory = _state_directory()
    directory.mkdir(mode=0o700, exist_ok=True)
    if directory.is_symlink():
        raise OSError("Unexpected ledger directory")
    path = directory / "colab-provision.sqlite3"
    with FileLock(str(directory / "colab-provision.lock"), timeout=4):
        if path.is_symlink():
            raise OSError("Unexpected ledger path")
        fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        os.close(fd)
        db = sqlite3.connect(path, timeout=4)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            db.execute("""CREATE TABLE IF NOT EXISTS launches (
                job_id TEXT PRIMARY KEY, model TEXT NOT NULL, account TEXT NOT NULL,
                notebook TEXT NOT NULL UNIQUE, state TEXT NOT NULL, endpoint TEXT
            )""")
            db.commit()
            yield db
        finally:
            db.close()


def _mark(db, job_id, state, endpoint=None):
    db.execute("UPDATE launches SET state=?, endpoint=? WHERE job_id=?", (state, endpoint, job_id))
    db.commit()


def _state_directory():
    if sys.platform.startswith("linux"):
        return Path(os.environ["STATE_DIRECTORY"])
    return Path(os.environ["LOCALAPPDATA"]) / "CloudOpsWorker"


def _change_cli_session(name, *, assignment=None, hardware=None, endpoint=None):
    """Read or conditionally change a single name under the CLI store's lock."""
    from colab_cli.state import SessionState, StateStore

    store = (StateStore(str(_state_directory() / "sessions.json")) if sys.platform.startswith("linux")
             else StateStore())
    path = Path(store.path)
    with store._rwlock.write_lock():
        if path.is_symlink():
            raise OSError("Unexpected session path")
        try:
            content = path.read_bytes()
        except FileNotFoundError:
            content = b""
        raw = json.loads(content) if content.strip() else {}
        if not isinstance(raw, dict):
            raise ValueError("Invalid Colab session store")
        current = raw.get(name)
        if assignment is None and endpoint is None:
            return name in raw
        if assignment is not None:
            if name in raw:
                return isinstance(current, dict) and current.get("endpoint") == assignment.endpoint
            variant, accelerator, _ = hardware
            info = assignment.runtime_proxy_info
            raw[name] = SessionState(
                name=name, endpoint=assignment.endpoint, token=info.token, url=info.url,
                token_expires_at=info.expires_at(), variant=variant.value, accelerator=accelerator.value,
            ).model_dump(mode="json")
        else:
            if not isinstance(current, dict) or current.get("endpoint") != endpoint:
                return False
            del raw[name]
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                temporary = Path(stream.name)
                stream.write(json.dumps(raw, ensure_ascii=True).encode("ascii"))
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return True


def _checked_endpoint(assignment):
    value = getattr(assignment, "endpoint", None)
    if not isinstance(value, str) or not ENDPOINT.fullmatch(value):
        raise _InvalidAssignment
    return value


def _readback(client, notebook, hardware, endpoint=None):
    from colab_cli.client import Assignment, GetAssignmentResponse, uuid_to_web_safe_base64

    variant, accelerator, shape = hardware
    lookup = client._get_assignment(notebook, variant, accelerator, shape)
    if isinstance(lookup, GetAssignmentResponse):
        if lookup.nbh != uuid_to_web_safe_base64(notebook):
            raise _InvalidAssignment
        if endpoint and any(row.endpoint == endpoint for row in client.list_assignments()):
            return "pending", None
        return "absent", None
    if not isinstance(lookup, Assignment):
        raise _InvalidAssignment
    found = _checked_endpoint(lookup)
    if endpoint is not None and endpoint != found:
        return "conflict", None
    matched = [row for row in client.list_assignments() if row.endpoint == found]
    if not matched:
        return "pending", None
    if (len(matched) == 1 and matched[0].accelerator == accelerator
            and matched[0].variant.name == variant.name):
        return "active", lookup
    return "conflict", None


def _confirmed_launch(client, db, job_id, name, notebook, hardware, endpoint=None, *, submission=""):
    for delay in READBACK_DELAYS:
        if delay:
            time.sleep(delay)
        try:
            status, assignment = _readback(client, notebook, hardware, endpoint)
        except Exception as error:
            detail = f"Colab 活动会话回查失败（{_failure_detail(error)}）。"
            continue
        if status == "active":
            break
        if status == "conflict":
            return _result(False, submission + "Colab 活动会话的标识或机型与本次申请不符。" + MANUAL)
        if status == "pending":
            detail = "Colab 的两项会话查询在回查窗口内未能一致确认本次会话。"
        else:
            detail = "Colab 在回查窗口内未查到本次申请对应的活动会话。"
    else:
        return _result(False, submission + detail + MANUAL)
    _mark(db, job_id, "active", assignment.endpoint)
    try:
        named = _change_cli_session(name, assignment=assignment, hardware=hardware)
    except (OSError, ValueError):
        named = False
    if not named:
        return _result(True, submission + "Colab 已回读到本次活动会话，本机 CLI 名称未登记。" + MANUAL)
    return _result(True, submission + f"Colab 已回读到活动会话 {name}。" + MANUAL)


def _http_status(error):
    status = getattr(getattr(error, "response", None), "status_code", None)
    return status if type(status) is int else None


def _failure_detail(error):
    from colab_cli.client import ColabRequestError
    from pydantic import ValidationError
    from requests.exceptions import ConnectionError, JSONDecodeError, RequestException, Timeout
    from urllib3.exceptions import ReadTimeoutError

    status = _http_status(error)
    if status in PUBLIC_HTTP_STATUSES:
        return f"HTTP {status}"
    if isinstance(error, ColabRequestError) or status is not None:
        return "HTTP 错误"
    body_timeout = isinstance(error, ConnectionError) and any(
        isinstance(cause, ReadTimeoutError) for cause in error.args
    )
    if isinstance(error, (Timeout, TimeoutError)) or body_timeout:
        return "传输超时"
    if isinstance(error, (json.JSONDecodeError, JSONDecodeError, ValidationError, _InvalidAssignment)):
        return "响应解码或格式校验失败"
    if isinstance(error, RequestException):
        return "网络传输错误"
    return "结果未确认"


def _launch(client, db, account, model, job_id, name, hardware, record):
    from colab_cli.client import GetAssignmentResponse, uuid_to_web_safe_base64

    if record:
        if record["state"] not in {"pending", "active"}:
            return _result(False, "此 Colab 申请已有处理记录。" + MANUAL)
        return _confirmed_launch(client, db, job_id, name, UUID(record["notebook"]), hardware, record["endpoint"])

    try:
        status, reason = _availability(_usage(client), model)
    except Exception as error:
        return _result(False, f"Colab 提交前资格查询失败（{_failure_detail(error)}）。")
    if status != "ready":
        return _result(False, reason)
    if _change_cli_session(name):
        return _result(False, "本机已有同名 Colab 会话，申请已取消")
    notebook = uuid4()
    variant, accelerator, shape = hardware
    try:
        ticket = client._get_assignment(notebook, variant, accelerator, shape)
    except Exception as error:
        return _result(False, f"Colab 分配许可查询失败（{_failure_detail(error)}）。")
    if (not isinstance(ticket, GetAssignmentResponse) or not ticket.token
            or ticket.nbh != uuid_to_web_safe_base64(notebook)):
        return _result(False, "Colab 未返回绑定到本次申请的分配许可")
    db.execute("INSERT INTO launches VALUES (?, ?, ?, ?, 'pending', NULL)",
               (job_id, model, account, str(notebook)))
    db.commit()
    try:
        # Use the CLI's two-step allocation, with one POST and no replay.
        created = client._post_assignment(notebook, ticket.token, variant, accelerator, shape)
        endpoint = _checked_endpoint(created)
    except Exception as error:
        status = _http_status(error)
        if status in REJECTED_STATUSES:
            _mark(db, job_id, "rejected")
            return _result(False, f"Colab 拒绝了申请（HTTP {status}）。")
        submission = f"Colab 分配提交结果未确认（{_failure_detail(error)}）。"
        return _confirmed_launch(client, db, job_id, name, notebook, hardware, submission=submission)
    _mark(db, job_id, "pending", endpoint)
    return _confirmed_launch(client, db, job_id, name, notebook, hardware, endpoint)


def _confirm_release(db, job_id, name, endpoint):
    _mark(db, job_id, "released", endpoint)
    if endpoint:
        try:
            _change_cli_session(name, endpoint=endpoint)
        except (OSError, ValueError):
            return _result(True, "Colab 回读已无该活动会话，本机 CLI 记录未能清理。")
    return _result(True, "Colab 回读已无该活动会话。")


def _stop(client, db, job_id, name, hardware, record):
    if not record or record["state"] == "rejected":
        return _result(False, "没有可释放的面板 Colab 申请记录")
    if record["state"] == "released":
        return _result(True, "此前回读已确认该 Colab 会话不再活动")
    notebook, endpoint = UUID(record["notebook"]), record["endpoint"]
    status, assignment = _readback(client, notebook, hardware, endpoint)
    if status == "absent" and endpoint and record["state"] != "pending":
        return _confirm_release(db, job_id, name, endpoint)
    if status != "active":
        return _result(False, "未能回读确认这条申请对应的活动会话。" + MANUAL)
    if record["state"] == "releasing":
        return _result(False, "已提交过释放，回读时该 Colab 会话仍活动。" + MANUAL)

    endpoint = assignment.endpoint
    _mark(db, job_id, "releasing", endpoint)
    refusal = None
    try:
        client.unassign(endpoint)
    except Exception as error:
        status = _http_status(error)
        if status in REJECTED_STATUSES:
            refusal = f"Colab 拒绝了释放（HTTP {status}）。"
    try:
        status, _ = _readback(client, notebook, hardware, endpoint)
    except Exception:
        return _result(False, (refusal or "") + "释放结果未获 Colab 回读确认。" + MANUAL)
    if status == "absent":
        return _confirm_release(db, job_id, name, endpoint)
    if status == "active":
        return _result(False, (refusal or "") + "Colab 回读显示该会话仍活动。" + MANUAL)
    return _result(False, "Colab 回读未能确认该会话是否已释放。" + MANUAL)


def _dispatch(action, args):
    if action == "options" and not args:
        with _client() as (client, _):
            return _probe(client)
    if action not in {"launch", "stop"} or len(args) != 2 or args[0] not in MODELS or not _uuid(args[1]):
        return _result(False, "Colab 命令无效")
    from colab_cli.commands.session import resolve_runtime_options

    model, job_id = args[0], _uuid(args[1])
    _, kind = MODELS[model]
    hardware = resolve_runtime_options(**{kind: model} if kind else {})
    name = "cloudops-" + UUID(job_id).hex
    with _ledger() as db, _client() as (client, account):
        record = db.execute("SELECT * FROM launches WHERE job_id=?", (job_id,)).fetchone()
        if record and (record["model"] != model or record["account"] != account):
            return _result(False, "Colab 作业的机型或 OAuth 账号与原申请不符")
        if action == "stop":
            return _stop(client, db, job_id, name, hardware, record)
        return _launch(client, db, account, model, job_id, name, hardware, record)


def _main(action, args):
    import webbrowser

    def interactive(*_args, **_kwargs):
        raise _Permission

    webbrowser.open = webbrowser.open_new = webbrowser.open_new_tab = interactive
    if hasattr(os, "startfile"):
        os.startfile = interactive
    logging.disable(logging.CRITICAL)
    try:
        # CLI libraries must never emit credentials or interactive prompts.
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return _dispatch(action, args)
    except Exception as error:
        denied = isinstance(error, _Permission) or _http_status(error) in {401, 403}
        if action == "options":
            return {"status": "permission" if denied else "unknown"}
        source = "A1" if sys.platform.startswith("linux") else "本机"
        return _result(False, f"{source} 的 Colab OAuth 授权不可用" if denied else UNCONFIRMED)


if __name__ == "__main__" and len(sys.argv) >= 2:
    print(json.dumps(_main(sys.argv[1], sys.argv[2:]), ensure_ascii=True, allow_nan=False))
