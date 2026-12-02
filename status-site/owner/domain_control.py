"""Read registered domains and handle confirmed DNS jobs through the local Alibaba Cloud launcher."""

from contextlib import contextmanager
import datetime as dt
import hashlib
import hmac
import ipaddress
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import threading
import time
import tomllib


INVENTORY = Path(__file__).with_name("inventory.json")
CODEX_PROFILE = Path.home() / ".codex"
PACKAGE = "mcp-remote-alibaba-cloud"
ENDPOINT = os.environ.get("CLOUDOPS_ALIYUN_MCP_ENDPOINT")
OAUTH_ORIGINS = {"https://signin.aliyun.com", "https://oauth.aliyun.com"}
DNS_PAGE_SIZE = 100
TIMEOUT = 25
READ_TOOLS = {"dns_list", "list", "detail"}
ALIYUN_ACCOUNT = "dns-main"
PLAN_SECONDS = 600
PROVIDER_PLAN = re.compile(r"[0-9a-f]{64}")
PLAN_HANDLE = re.compile(r"dns1\.([0-9]{1,12})\.([0-9a-f]{64})\.([0-9a-f]{64})")
QUERY_ERRORS = (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError, queue.Empty)
DNS_LABEL = re.compile(r"[a-z0-9_](?:[a-z0-9_-]{0,61}[a-z0-9_])?")
SENSITIVE_LABELS = {
    "admin", "acme", "asverify", "database", "db", "dev", "dkim", "dmarc", "domainkey",
    "intranet", "internal", "localhost", "local", "management", "metrics", "private",
    "redis", "secret", "ssh", "staging", "tailscale", "verify", "verification", "vpn",
}


def _dns_name(value):
    if not isinstance(value, str):
        return None
    name = value.removesuffix(".").lower()
    if len(name) <= 253 and all(DNS_LABEL.fullmatch(label) for label in name.split(".")):
        return name
    return None


def _inventory_names(inventory, *, account=None):
    names = {}
    for item in inventory["domains"]:
        name = _dns_name(item["name"])
        if name and "." in name and "_" not in name and (account is None or item.get("account") == account):
            names[name] = item["name"]
    return names


def _allowed_domains(inventory):
    registered = _inventory_names(json.loads(INVENTORY.read_text(encoding="utf-8")), account=ALIYUN_ACCOUNT)
    requested = _inventory_names(inventory)
    return {name: key for name, key in registered.items() if name in requested}


def _launcher():
    profile = Path(os.environ.get("CODEX_HOME") or CODEX_PROFILE)
    config = tomllib.loads((profile / "config.toml").read_text(encoding="utf-8"))
    spec = config["mcp_servers"]["aliyun-domain"]
    command = Path(spec["command"])
    npx, yes, package, endpoint, flag, transport = spec["args"]
    origins = spec["env"]["MCP_REMOTE_TRUSTED_ORIGINS"]
    version = package.removeprefix(f"{PACKAGE}@")
    if (command.name.lower() != "node.exe" or not command.is_absolute()
            or Path(npx).name != "npx-cli.js" or yes != "-y"
            or package != f"{PACKAGE}@{version}" or not re.fullmatch(r"\d+\.\d+\.\d+", version)
            or endpoint != ENDPOINT or (flag, transport) != ("--transport", "http-only")
            or set(origins.split(",")) != OAUTH_ORIGINS):
        raise ValueError("Unexpected Alibaba Cloud MCP launcher configuration")

    # Start the already installed package directly so the collector can terminate its only process.
    # The vendor's device mode reuses its own cached authorization without opening a browser.
    cache = Path(os.environ.get("npm_config_cache") or Path(os.environ["LOCALAPPDATA"]) / "npm-cache")
    for package_file in sorted(cache.glob(f"_npx/*/node_modules/{PACKAGE}/package.json")):
        metadata = json.loads(package_file.read_text(encoding="utf-8"))
        proxy = package_file.parent / "dist/proxy.js"
        if metadata.get("name") == PACKAGE and metadata.get("version") == version and proxy.is_file():
            return [str(command), str(proxy), endpoint, flag, transport, "--device-code"], {
                **os.environ, "MCP_REMOTE_TRUSTED_ORIGINS": origins,
            }
    raise FileNotFoundError("The configured Alibaba Cloud MCP package is absent from the local npm cache")


class _Mcp:
    def __init__(self, process, allowed, deadline, create=False):
        self.process = process
        self.allowed = allowed
        self.deadline = deadline
        self.tools = READ_TOOLS | {"dns_create"} if create else READ_TOOLS
        self.responses = queue.Queue()
        self.request_id = 0
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            for line in self.process.stdout:
                self.responses.put(json.loads(line))
        except (OSError, ValueError):
            pass
        finally:
            self.responses.put(None)

    def _send(self, message):
        self.process.stdin.write(json.dumps({"jsonrpc": "2.0", **message}).encode("utf-8") + b"\n")
        self.process.stdin.flush()

    def _request(self, method, params):
        if time.monotonic() >= self.deadline:
            raise TimeoutError("Alibaba Cloud MCP deadline elapsed")
        self.request_id += 1
        request_id = self.request_id
        self._send({"id": request_id, "method": method, "params": params})
        while True:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Alibaba Cloud MCP deadline elapsed")
            response = self.responses.get(timeout=remaining)
            if response is None:
                raise OSError("Alibaba Cloud MCP session ended")
            if response.get("id") == request_id:
                if "error" in response:
                    raise ValueError("Alibaba Cloud MCP request failed")
                return response["result"]

    def initialize(self):
        self._request("initialize", {
            "protocolVersion": "2024-11-05", "capabilities": {},
            "clientInfo": {"name": "owner-domain-inventory", "version": "1"},
        })
        self._send({"method": "notifications/initialized"})

    def call(self, tool, name, **params):
        if tool not in self.tools or name not in self.allowed:
            raise ValueError("Alibaba Cloud MCP call is outside the inventory scope")
        result = self._request("tools/call", {"name": tool, "arguments": {"domain": name, **params}})
        if result.get("isError"):
            raise ValueError("Alibaba Cloud MCP query failed")
        if isinstance(result.get("structuredContent"), dict):
            return result["structuredContent"]
        return json.loads(result["content"][0]["text"])


@contextmanager
def _session(names, *, create=False):
    command, env = _launcher()
    with subprocess.Popen(
        command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        mcp = _Mcp(process, names, time.monotonic() + TIMEOUT, create=create)
        try:
            mcp.initialize()
            yield mcp
        finally:
            if process.poll() is None:
                process.kill()
            process.wait()
            mcp.reader.join()


def _expiry(value):
    if not isinstance(value, str):
        return None
    try:
        if len(value) == 10:
            return dt.date.fromisoformat(value).isoformat()
        stamp = dt.datetime.fromisoformat(value)
        return stamp.isoformat() if stamp.utcoffset() is not None else None
    except ValueError:
        return None


def _sensitive(name):
    return ("_" in name or "*" in name or bool(SENSITIVE_LABELS.intersection(re.split(r"[.\-]", name)))
            or any(label.startswith("gv-") or re.fullmatch(r"[0-9a-f]{16,}", label) for label in name.split(".")))


def _safe_value(name, host, kind, status, line, value):
    if status != "ENABLE" or line != "default" or not host or _sensitive(host) or not isinstance(value, str):
        return None
    if kind in {"A", "AAAA"}:
        if "%" in value:
            return None
        try:
            ip = ipaddress.ip_address(value)
        except ValueError:
            return None
        expected_version = 4 if kind == "A" else 6
        if ip.version == expected_version and ip.is_global and not (ip.is_multicast or ip.is_reserved):
            return str(ip)
    elif kind in {"CNAME", "MX", "NS"}:
        target = _dns_name(value)
        # An external CNAME can be an opaque ownership-verification token.
        if (target and "." in target and not _sensitive(target)
                and (kind != "CNAME" or target == name or target.endswith(f".{name}"))):
            return target
    return None


def _relative_host(value):
    if value in ("@", "*"):
        return value
    if isinstance(value, str) and value.startswith("*."):
        suffix = _dns_name(value[2:])
        return f"*.{suffix}" if suffix else None
    return _dns_name(value)


def _record(name, row):
    host = _relative_host(row["host"])
    kind = row["type"]
    line = row["line"]
    status = row["status"]
    ttl = row["ttl"]
    return {
        "host": host,
        "type": kind if re.fullmatch(r"[A-Z0-9_]{1,24}", kind) else None,
        "ttl": ttl if type(ttl) is int and ttl >= 0 else None,
        "line": line if re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", line) else None,
        "status": status if status in {"ENABLE", "DISABLE"} else None,
        "value": _safe_value(name, host, kind, status, line, row.get("value")),
    }


def _record_rows(mcp, name, **filters):
    records = {}
    page = 1
    total = None
    while True:
        data = mcp.call("dns_list", name, limit=DNS_PAGE_SIZE, page=page, **filters, **{"show-values": False})
        rows = data["records"]
        if total is None:
            total = data["total"]
        if (data["domain"] != name or data["status"] != "completed" or data["page"] != page
                or data["total"] != total or data["count"] != len(rows)):
            raise ValueError("Incomplete Alibaba Cloud DNS inventory")
        for row in rows:
            record_id = row["record_id"]
            if row["domain"] != name or record_id in records:
                raise ValueError("Inconsistent Alibaba Cloud DNS inventory")
            records[record_id] = row
        if data["has_more"] is False and len(records) == total:
            return list(records.values())
        if data["has_more"] is not True or not rows or len(records) >= total:
            raise ValueError("Incomplete Alibaba Cloud DNS inventory pagination")
        page += 1


def _registration(mcp, name, result):
    try:
        listing = mcp.call("list", name, view="summary", limit=100, page=1)
        rows = [row for row in listing["domains"] if _dns_name(row["domain"]) == name]
        if len(rows) == 1:
            result["expiresAt"] = _expiry(rows[0].get("expires_at"))
            auto_renew = rows[0].get("auto_renew")
            if isinstance(auto_renew, bool):
                result["autoRenew"] = auto_renew
    except QUERY_ERRORS:
        pass

    if result["expiresAt"] is None:
        detail = mcp.call("detail", name, view="summary")
        if _dns_name(detail.get("domain")) == name:
            result["expiresAt"] = _expiry(detail.get("expires_at"))


def domains(inventory):
    """Return sanitized live fields keyed by the matching registered entries in local inventory."""
    try:
        names = _allowed_domains(inventory)
    except (KeyError, TypeError, ValueError, OSError):
        return {}

    result = {key: {"records": None, "expiresAt": None, "autoRenew": None} for key in names.values()}
    if not names:
        return result

    try:
        with _session(names) as mcp:
            for name, key in names.items():
                try:
                    result[key]["records"] = [_record(name, row) for row in _record_rows(mcp, name)]
                except QUERY_ERRORS:
                    pass
                try:
                    _registration(mcp, name, result[key])
                except QUERY_ERRORS:
                    pass
    except QUERY_ERRORS:
        pass
    return result


def _record_value(kind, value):
    if not isinstance(value, str) or len(value) > 254 or "%" in value:
        return None
    if kind == "CNAME":
        target = _dns_name(value)
        return target if target and "." in target and "_" not in target else None
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return str(address) if (kind, address.version) in {("A", 4), ("AAAA", 6)} else None


def _new_record(job):
    domain = _dns_name(job["domain"])
    host = _relative_host(job["host"])
    kind = job["type"].upper()
    ttl = job.get("ttl")
    if ttl in (None, ""):
        ttl = 600
    if isinstance(ttl, str) and re.fullmatch(r"[0-9]{1,5}", ttl):
        ttl = int(ttl)
    value = _record_value(kind, job["value"])
    if (not domain or not host or "_" in host or not value
            or (host != "@" and len(host) + 1 + len(domain) > 253)
            or type(ttl) is not int or not 1 <= ttl <= 86400):
        raise ValueError("Invalid DNS record")
    owner = domain if host == "@" else f"{host}.{domain}"
    if kind == "CNAME" and value == owner:
        raise ValueError("CNAME target is the record itself")
    return {"domain": domain, "host": host, "type": kind, "value": value, "ttl": ttl, "line": "default"}


def _plan_digest(expires, plan, record):
    # The queue authorizes use of the handle. The digest detects a worker payload mismatch.
    content = json.dumps([expires, plan, ALIYUN_ACCOUNT, record], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(content.encode("ascii")).hexdigest()


def _confirmed_plan(job, record):
    if job.get("confirmed", job.get("confirm")) is not True:
        raise ValueError("Explicit confirmation is required")
    handle = PLAN_HANDLE.fullmatch(job["planId"])
    if handle is None:
        raise ValueError("Invalid DNS plan handle")
    expiry_text, plan, checksum = handle.groups()
    expires = int(expiry_text)
    if not 0 < expires - time.time() <= PLAN_SECONDS:
        raise ValueError("Expired DNS plan handle")
    if "expiresAt" in job:
        deadline = dt.datetime.fromisoformat(job["expiresAt"])
        if deadline.utcoffset() is None or deadline <= dt.datetime.now(dt.timezone.utc):
            raise ValueError("Expired DNS worker job")
    if not hmac.compare_digest(checksum, _plan_digest(expires, plan, record)):
        raise ValueError("DNS plan does not match the confirmed record")
    return plan


def _matches(row, record):
    return (_dns_name(row.get("domain")) == record["domain"]
            and _relative_host(row.get("host")) == record["host"]
            and row.get("type") == record["type"]
            and row.get("ttl") == record["ttl"]
            and row.get("line") == record["line"]
            and row.get("status") == "ENABLE"
            and _record_value(record["type"], row.get("value")) == record["value"])


def _at_host(mcp, record):
    return [row for row in _record_rows(mcp, record["domain"], host=record["host"])
            if _relative_host(row["host"]) == record["host"]]


def _preview(mcp, record):
    name = record["domain"]
    args = {key: value for key, value in record.items() if key != "domain"}
    result = mcp.call("dns_create", name, **args)
    plan = result.get("plan_id", "")
    confirmation = result.get("confirmation", {})
    if (result.get("action") != "dns_create" or result.get("status") != "confirmation_required"
            or result.get("domain") != name or result.get("submitted") is not False
            or result.get("confirmation_required") is not True or result["before"] is not None
            or not _matches(result["after"], record) or not PROVIDER_PLAN.fullmatch(plan)
            or confirmation != {"confirm": True, "confirm_domain": name, "plan_id": plan}):
        raise ValueError("Alibaba Cloud did not return a matching DNS plan")
    expires = int(time.time()) + PLAN_SECONDS
    owner = name if record["host"] == "@" else f"{record['host']}.{name}"
    summary = f"预览新增 {owner} {record['type']} → {record['value']}，TTL {record['ttl']} 秒，默认线路"
    if len(summary) > 250:
        summary = "阿里云已生成新增预览，请在作业详情核对主机、类型、值、TTL 和默认线路"
    return {"ok": True, "summary": summary, "planId": f"dns1.{expires}.{plan}.{_plan_digest(expires, plan, record)}"}


def execute_dns(job, inventory):
    """Process a preview or an explicitly confirmed job received from the trusted owner queue."""
    try:
        kind = job["kind"]
        if kind not in {"dns-preview", "dns-apply"}:
            raise ValueError("Unknown DNS job")
        record = _new_record(job)
        name = record["domain"]
        if name not in _allowed_domains(inventory) or job.get("domainAccount", ALIYUN_ACCOUNT) != ALIYUN_ACCOUNT:
            return {"ok": False, "summary": "域名不在已登记的阿里云清单内"}
    except QUERY_ERRORS:
        return {"ok": False, "summary": "DNS 作业参数无效，请核对域名、主机、类型、值和 TTL"}

    if kind == "dns-apply":
        try:
            _confirmed_plan(job, record)
        except QUERY_ERRORS:
            return {"ok": False, "summary": "DNS 预览无效、过期、已变化或缺少明确确认，请重新预览"}

    try:
        with _session({name}, create=True) as mcp:
            existing = _at_host(mcp, record)
            if existing:
                if kind == "dns-apply" and len(existing) == 1 and _matches(existing[0], record):
                    return {"ok": True, "summary": "已回读到完全相同的 DNS 记录，无需重复新增"}
                return {"ok": False, "summary": "该主机已有 DNS 记录，新增作业已停止"}
            if kind == "dns-preview":
                try:
                    return _preview(mcp, record)
                except QUERY_ERRORS:
                    return {"ok": False, "summary": "阿里云未返回有效的 DNS 预览，请核对解析权限和套餐最低 TTL"}
            try:
                plan = _confirmed_plan(job, record)
            except QUERY_ERRORS:
                return {"ok": False, "summary": "DNS 确认已过期，请重新预览"}
            params = {key: value for key, value in record.items() if key != "domain"}
            try:
                mcp.call("dns_create", name, **params,
                         **{"confirm": True, "confirm-domain": name, "plan-id": plan})
            except QUERY_ERRORS:
                # A lost response does not establish whether the provider submitted the change.
                pass
    except QUERY_ERRORS:
        return {"ok": False, "summary": "本机阿里云授权查询不可用，DNS 作业未继续"}

    try:
        # Use a fresh read-only session so an interrupted write response cannot block readback.
        with _session({name}) as mcp:
            existing = _at_host(mcp, record)
            if len(existing) == 1 and _matches(existing[0], record):
                return {"ok": True, "summary": "阿里云已保存并回读确认新增记录，公网生效状态待核对"}
    except QUERY_ERRORS:
        return {"ok": False, "summary": "DNS 提交结果未确认，阿里云回读不可用，请在控制台核对"}
    return {"ok": False, "summary": "阿里云未返回目标记录，提交可能被拒绝或预览已失效，请在控制台核对"}
