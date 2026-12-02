"""Read the registered RAKsmart VPS using the same Windows client as key enrollment."""

import datetime as dt
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import urlencode


REGISTERED_IP = os.environ.get("CLOUDOPS_RAK_SERVICE_IP", "198.51.100.20")
SERVICE_STATES = ("Active", "Suspended", "Pending", "Terminated", "Cancelled")
POWER_STATES = ("running", "shut_off", "paused", "pending", "reinstalling", "error")
BILLING_CYCLES = ("Monthly", "Quarterly", "Annually", "Hourly")

def get(path, **query):
    if query:
        path += "?" + urlencode(query)
    helper = Path(__file__).with_name("Read-RaksmartApi.ps1")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    response = subprocess.run(
        [str(powershell), "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden",
         "-ExecutionPolicy", "RemoteSigned", "-File", str(helper), "-ApiPath", path],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=17, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    if response.returncode == 2:
        raise PermissionError("RAKsmart request denied")
    if response.returncode == 3:
        raise ValueError("Local credential unavailable")
    if response.returncode or len(response.stdout) > 1048576:
        raise OSError("RAKsmart request unavailable")
    payload = json.loads(response.stdout)
    if not isinstance(payload, dict):
        raise ValueError("Unexpected RAKsmart response shape")
    return payload


def list_first_page(limit, **filters):
    payload = get("/vps", offset=0, limit=limit, **filters)
    count, rows = payload.get("count"), payload.get("services")
    if (type(count) is not int or count < 0 or payload.get("offset") != 0
            or payload.get("limit") != limit or not isinstance(rows, list)
            or len(rows) != min(count, limit) or not all(isinstance(row, dict) for row in rows)):
        raise ValueError("RAKsmart provided an incomplete first page")
    return count, rows


def has_registered_ip(interfaces):
    if not isinstance(interfaces, list) or not all(isinstance(row, dict) for row in interfaces):
        raise ValueError("RAKsmart VPS interface data is unavailable")
    for row in interfaces:
        address = row.get("ip_address")
        floating = row.get("floating_ips")
        if address == REGISTERED_IP or (isinstance(floating, list) and REGISTERED_IP in floating):
            return True

    # Incomplete interface data cannot establish that the registered IP is absent.
    for row in interfaces:
        address = row.get("ip_address")
        floating = row.get("floating_ips")
        if not isinstance(address, str) or (floating is not None and not isinstance(floating, list)):
            raise ValueError("RAKsmart VPS interface addresses are incomplete")
        for item in [address, *(floating or [])]:
            if not isinstance(item, str):
                raise ValueError("RAKsmart VPS interface address is malformed")
            ipaddress.ip_address(item)
    return False


def account_balance(account):
    amount, currency = account.get("credit"), account.get("credit_suffix")
    if (isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency)
            and isinstance(amount, str) and re.fullmatch(r"-?[0-9]{1,14}(?:\.[0-9]{1,6})?", amount)):
        return {"amount": amount, "currency": currency}
    return None


def instance_summary(detail):
    service = detail["service"]
    fields = (
        ("serviceState", service.get("domainstatus"), SERVICE_STATES),
        ("powerState", detail.get("status"), POWER_STATES),
        ("billingCycle", service.get("billingcycle"), BILLING_CYCLES),
    )
    result = {key: value for key, value, allowed in fields if value in allowed}
    due = service.get("nextduedate")
    if isinstance(due, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", due):
        try:
            result["nextDueDate"] = dt.date.fromisoformat(due).isoformat()
        except ValueError:
            pass
    return result


def lookup(result):
    visible, _ = list_first_page(1)
    result["visibleInstances"] = visible
    count, candidates = list_first_page(2, search=REGISTERED_IP) if visible else (0, [])
    result["coverage"] = {"candidateCount": count, "verifiedCount": 0}
    if count > visible:
        raise ValueError("RAKsmart VPS counts changed during lookup")
    if count == 0:
        result.update(status="not_found", note="当前 API 账户的 VPS 搜索未找到已登记主机。")
        return
    if count > 1:
        result.update(status="ambiguous", note="已登记地址匹配到多个搜索候选，无法确认主机绑定。")
        return

    service_id = candidates[0].get("id")
    if type(service_id) is not int or not 0 < service_id < 2**63:
        raise ValueError("RAKsmart search candidate did not include a valid service ID")
    detail = get(f"/vps/{service_id}")
    service = detail.get("service")
    if not isinstance(service, dict) or type(service.get("id")) is not int or service["id"] != service_id:
        raise ValueError("RAKsmart VPS detail did not confirm the candidate service")
    matched = has_registered_ip(detail.get("interfaces"))
    result["coverage"]["verifiedCount"] = 1
    if not matched:
        result.update(status="not_found", note="当前 API 账户的唯一搜索候选未绑定已登记地址。")
        return

    result.update(status="matched", note="已通过 VPS 网卡地址确认主机绑定。", matchedIp=REGISTERED_IP, instance=instance_summary(detail),
                  traffic={"status": "unknown", "remainingBytes": None, "reason": "billing_usage_unavailable"})
    try:
        balance = account_balance(get("/user"))
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        return
    if balance is not None:
        result["balance"] = balance


def rak_status():
    """Return only the fields permitted in the private owner snapshot."""
    base = os.environ.get("LOCALAPPDATA")
    if os.name != "nt" or not base or not (Path(base) / "cloudops-status/rak-api-key.xml").is_file():
        return {"status": "unconfigured", "note": "当前 Windows 用户尚未配置 RAKsmart API Key。"}
    result = {"status": "unavailable", "note": "RAKsmart API 暂未返回可核实的结果。"}
    try:
        lookup(result)
    except PermissionError:
        result["note"] = "RAKsmart API 拒绝了当前查询。"
    except (OSError, subprocess.SubprocessError, ValueError, RecursionError):
        pass
    result["checkedAt"] = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    return result
