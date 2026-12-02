"""Read the single Colab account using dedicated Linux ADC.

Systemd credentials: colab-adc (authorized_user JSON), colab-account (SHA-256
of the verified email, stripped and casefolded as UTF-8). For manual Linux
checks, use CLOUDOPS_COLAB_ADC_FILE and CLOUDOPS_COLAB_ACCOUNT_SHA256 instead.
The CLI emits only the public shape: `colab_query.py [metrics|options]`.
"""

from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from hmac import compare_digest
import json
import math
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from threading import Lock
from time import monotonic


_USERINFO = "https://openidconnect.googleapis.com/v1/userinfo"
_TUNNEL = "https://colab.research.google.com/tun/m"
_SCOPES = {"openid", "https://www.googleapis.com/auth/userinfo.email",
           "https://www.googleapis.com/auth/colaboratory"}
_ADC_SCOPES = _SCOPES | {"https://www.googleapis.com/auth/cloud-platform"}
_MODELS = {"CPU": None, "T4": "eligibleGpus", "L4": "eligibleGpus",
           "A100": "eligibleGpus", "G4": "eligibleGpus", "H100": "eligibleGpus",
           "V5E1": "eligibleTpus", "V6E1": "eligibleTpus"}
_CACHE_TTL = 45
_QUERY_TIMEOUT = 16
_REQUEST_TIMEOUT = 4
_MAX_RESPONSE = 256 * 1024
_AUTH_ENV = ("CREDENTIALS_DIRECTORY", "CLOUDOPS_COLAB_ADC_FILE", "CLOUDOPS_COLAB_ACCOUNT_SHA256")
_lock = Lock()
_cache = None


class _AuthorizationRequired(Exception):
    pass


def _record(status, **values):
    return {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "status": status,
            "balance": None, "rate": None, "active": None, "devices": None,
            "eligibleGpus": None, "eligibleTpus": None, **values}


def _credential_paths():
    if not sys.platform.startswith("linux"):
        raise _AuthorizationRequired
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if directory:
        root = Path(directory)
        for prefix in ("cloud_", "cloud.", ""):
            adc_path = root / (prefix + "colab-adc")
            if adc_path.exists():
                return adc_path, root / (prefix + "colab-account")
        raise _AuthorizationRequired
    adc = os.environ.get("CLOUDOPS_COLAB_ADC_FILE")
    if not adc or not os.environ.get("CLOUDOPS_COLAB_ACCOUNT_SHA256"):
        raise _AuthorizationRequired
    return Path(adc), None


def _check_private(metadata, *, systemd_credentials=False):
    # systemd can leave the file root-owned and grant the service UID a read
    # ACL. The ACL mask appears as the group-read bit in stat().
    forbidden = 0o037 if systemd_credentials and metadata.st_uid == 0 else 0o077
    if (not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & forbidden
            or metadata.st_uid not in {0, os.geteuid()} or not 0 < metadata.st_size <= 16384):
        raise _AuthorizationRequired


def _private_stat(path, *, systemd_credentials=False):
    if not path.is_absolute():
        raise _AuthorizationRequired
    metadata = path.lstat()
    _check_private(metadata, systemd_credentials=systemd_credentials)
    return (metadata.st_dev, metadata.st_ino, metadata.st_mtime_ns, metadata.st_ctime_ns)


def _read_private(path, *, systemd_credentials=False):
    if not path.is_absolute():
        raise _AuthorizationRequired
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        _check_private(os.fstat(stream.fileno()), systemd_credentials=systemd_credentials)
        data = stream.read(16385)
    if len(data) > 16384:
        raise _AuthorizationRequired
    return data.decode("utf-8")


def _number(value):
    return type(value) in (int, float) and abs(value) < 1e100 and math.isfinite(value)


def _get_json(session, url, *, colab=False):
    headers = {"Accept": "application/json"}
    if colab:
        headers["X-Colab-Client-Agent"] = "colab-cli"
    with session.get(url, headers=headers, params={"authuser": "0"} if colab else None,
                     timeout=_REQUEST_TIMEOUT, allow_redirects=False, stream=True) as response:
        if response.status_code in (401, 403):
            raise _AuthorizationRequired
        if response.status_code != 200:
            raise ValueError("Colab query failed")
        body = bytearray()
        for chunk in response.iter_content(8192):
            body.extend(chunk)
            if len(body) > _MAX_RESPONSE:
                raise ValueError("Oversized query response")
    result = json.loads(bytes(body).removeprefix(b")]}'\n"))
    if not isinstance(result, dict):
        raise ValueError("Unexpected query response")
    return result


def _check_account(session, expected):
    identity = _get_json(session, _USERINFO)
    email = identity.get("email")
    if identity.get("email_verified") is not True or not isinstance(email, str) or not email.strip():
        raise _AuthorizationRequired
    digest = hashlib.sha256(email.strip().casefold().encode("utf-8")).hexdigest()
    if not compare_digest(digest, expected):
        raise _AuthorizationRequired
    subject = identity.get("sub")
    if not isinstance(subject, str) or not subject:
        raise _AuthorizationRequired
    return hashlib.sha256(subject.encode("utf-8")).hexdigest()


def _project(usage, sessions):
    balance, rate = usage.get("currentBalance"), usage.get("consumptionRateHourly")
    assignments = sessions.get("assignments")
    if not _number(balance) or not _number(rate) or rate < 0 or not isinstance(assignments, list):
        raise ValueError("Unexpected account metrics")
    devices = []
    for row in assignments:
        if not isinstance(row, dict) or type(row.get("accelerator")) is not str:
            raise ValueError("Unexpected assignment")
        accelerator = row["accelerator"]
        if accelerator == "NONE":
            accelerator = "CPU"
        devices.append(accelerator if accelerator in _MODELS else "UNKNOWN")
    eligibility = {}
    for key in ("eligibleGpus", "eligibleTpus"):
        values = usage.get(key)
        eligible = None
        if isinstance(values, list) and all(type(value) is str for value in values):
            eligible = [label for label, field in _MODELS.items() if field == key and label in values]
        eligibility[key] = eligible
    return _record("ok", balance=balance, rate=rate, active=len(devices), devices=devices, **eligibility)


@contextmanager
def authorized_session(*, require_scopes=False):
    """Refresh the dedicated credential and bind the expected Google identity."""
    try:
        adc, account = _credential_paths()
        expected = (_read_private(account, systemd_credentials=True) if account
                    else os.environ["CLOUDOPS_COLAB_ACCOUNT_SHA256"]).strip()
        info = json.loads(_read_private(adc, systemd_credentials=account is not None))
        fields = ("client_id", "client_secret", "refresh_token")
        if (not re.fullmatch(r"[0-9a-f]{64}", expected) or not isinstance(info, dict)
                or info.get("type") != "authorized_user"
                or any(not isinstance(info.get(key), str) or not info[key].strip() for key in fields)):
            raise _AuthorizationRequired
    except (OSError, ValueError, _AuthorizationRequired):
        raise _AuthorizationRequired from None

    import requests
    from google.auth.exceptions import RefreshError
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    credentials = Credentials.from_authorized_user_info({key: info[key] for key in fields})
    with requests.Session() as session:
        session.trust_env = False
        transport = Request(session=session)

        def refresh_request(url, method="GET", body=None, headers=None, **kwargs):
            return transport(url, method=method, body=body, headers=headers,
                             timeout=_REQUEST_TIMEOUT, allow_redirects=False)

        try:
            credentials.refresh(refresh_request)
        except RefreshError as error:
            payload = next((arg for arg in error.args if isinstance(arg, dict)), {})
            if payload.get("error") in ("invalid_grant", "invalid_client", "invalid_scope",
                                        "unauthorized_client", "access_denied", "invalid_request"):
                raise _AuthorizationRequired from None
            raise
        # The token response may omit scope when it matches the original grant.
        # For writes, require a recorded grant or explicit token response.
        granted = credentials.granted_scopes or info.get("scopes")
        if require_scopes and (not isinstance(granted, (list, tuple, set))
                               or not all(isinstance(scope, str) for scope in granted)
                               or set(granted) not in (_SCOPES, _ADC_SCOPES)):
            raise _AuthorizationRequired
        credentials.apply(session.headers)
        account_id = _check_account(session, expected)
        yield session, account_id


def _query():
    """Executed in a bounded child process. No CLI keyring or ADC discovery."""
    with authorized_session() as (session, _):
        usage = _get_json(session, f"{_TUNNEL}/ccu-info", colab=True)
        sessions = _get_json(session, f"{_TUNNEL}/assignments", colab=True)
        return _project(usage, sessions)


def metrics():
    """Return the fixed eight-field projection, coalescing calls in one process."""
    global _cache
    try:
        adc, account = _credential_paths()
        auth_env = {name: os.environ[name] for name in _AUTH_ENV if name in os.environ}
        signature = (_private_stat(adc, systemd_credentials=account is not None),
                     _private_stat(account, systemd_credentials=True) if account else None, auth_env)
    except (OSError, _AuthorizationRequired):
        return _record("authorization-required")
    with _lock:
        if _cache is not None and _cache[0] == signature and monotonic() < _cache[1]:
            return deepcopy(_cache[2])
        try:
            result = subprocess.run([sys.executable, "-I", "-B", str(Path(__file__).resolve()), "_sample"],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=auth_env, timeout=_QUERY_TIMEOUT, check=True)
            sample = json.loads(result.stdout)
        except (OSError, ValueError, subprocess.SubprocessError):
            sample = _record("unavailable")
        _cache = (signature, monotonic() + _CACHE_TTL, sample)
        return deepcopy(sample)


def options(sample=None):
    """Render six-field launch-preview rows from this or an earlier metrics call."""
    sample = metrics() if sample is None else sample
    balance, rate, active = sample.get("balance"), sample.get("rate"), sample.get("active")
    detail = f"当前余额 {balance:g} CU" if _number(balance) else "当前余额未知"
    detail += f" · 活跃会话 {active} 个" if type(active) is int else " · 活跃会话未知"
    detail += " · 实时库存以 Colab 提交时为准"
    cost = "账号接口未提供机型单价"
    if _number(rate):
        cost += f" · 当前账号总消耗 {rate:g} CU/h"
    rows = []
    for label, field in _MODELS.items():
        eligible = sample.get(field)
        if sample.get("status") == "authorization-required":
            status, reason = "permission", "A1 的 Colab 账号授权缺失、失效或账号不匹配"
        elif sample.get("status") != "ok" or not _number(balance):
            status, reason = "unknown", "暂时无法读取当前账号的申请资格"
        elif balance <= 0:
            status, reason = "unavailable", "付费算力点余额不足"
        elif field is None:
            status, reason = "unknown", "接口未单列标准 CPU 的账号资格"
        elif not isinstance(eligible, list):
            status, reason = "unknown", "接口未返回此类加速器的账号资格"
        elif label not in eligible:
            status, reason = "unavailable", "当前账号的申请资格列表未包含该加速器"
        else:
            status, reason = "ready", ""
        rows.append({"id": label.lower(), "label": label, "detail": detail,
                     "cost": cost, "status": status, "reason": reason})
    return rows


if __name__ == "__main__":
    action = sys.argv[1] if len(sys.argv) == 2 else "metrics" if len(sys.argv) == 1 else ""
    if action == "_sample":
        try:
            output = _query()
        except _AuthorizationRequired:
            output = _record("authorization-required")
        except Exception:
            output = _record("unavailable")
    elif action in {"metrics", "options"}:
        output = metrics() if action == "metrics" else options()
    else:
        raise SystemExit("Usage: colab_query.py [metrics|options]")
    print(json.dumps(output, ensure_ascii=True, allow_nan=False))
