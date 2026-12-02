"""Read-only GCE SSH readiness and explicit Windows OpenSSH over native IAP."""

import argparse
from base64 import b64decode
from binascii import Error as Base64Error
from datetime import datetime
from ipaddress import IPv4Network
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic, time
from urllib.parse import quote

OWNER = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(OWNER))
import gcp_lifecycle as lifecycle
import gcp_provision as gce


IAP_V4 = IPv4Network("35.235.240.0/20")
EMAIL = re.compile(r"[A-Za-z0-9_.+-]+@[A-Za-z0-9.-]+")
USERNAME = re.compile(r"[a-zA-Z_][a-zA-Z0-9_.-]{0,63}")
KEY_TYPES = {"ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521"}
LOGIN_PERMISSIONS = ["compute.instances.osLogin", "compute.instances.osAdminLogin"]


class PreflightError(Exception):
    pass


def public_key(line):
    parts = line.split()
    if len(parts) >= 2 and parts[0] in KEY_TYPES:
        try:
            blob = b64decode(parts[1], validate=True)
        except (ValueError, Base64Error):
            return None
        kind = parts[0].encode("ascii")
        if blob.startswith(len(kind).to_bytes(4, "big") + kind) and len(blob) > len(kind) + 4:
            return tuple(parts[:2])
    return None


def key_file(path):
    try:
        with path.open(encoding="utf-8") as stream:
            data = stream.read(16385)
    except OSError:
        raise PreflightError(f"无法读取本地公钥文件 {path.name}") from None
    if len(data) <= 16384 and len(data.splitlines()) == 1:
        key = public_key(data)
        if key:
            return key
    raise PreflightError("公钥文件应为单行 OpenSSH 公钥，支持 Ed25519、ECDSA 或 RSA")


def metadata(resource, field):
    items = (resource.get(field) or {}).get("items", [])
    values = {item["key"]: item["value"] for item in items}
    if len(values) != len(items):
        raise PreflightError("Google 返回重复的元数据键，无法核对登录模式")
    return values


def flag(values, name):
    value = values.get(name, "false").lower()
    if value not in {"true", "false"}:
        raise PreflightError(f"无法解释登录元数据 {name}")
    return value == "true"


def instance_key(values, username, key, now):
    for entry in values.get("ssh-keys", "").splitlines():
        owner, _, line = entry.partition(":")
        if owner != username or public_key(line) != key:
            continue
        marker = re.search(r"\sgoogle-ssh(?:\s|$)", line)
        if marker is None:
            return True
        try:
            expiry = json.loads(line[marker.end():])
            end = datetime.fromisoformat(expiry["expireOn"])
            if expiry.get("userName") == username and end.utcoffset() is not None and end.timestamp() > now:
                return True
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
    return False


def profile_key(profile, username, key, now):
    if not any(row.get("username") == username and row.get("operatingSystemType") == "LINUX"
               for row in profile.get("posixAccounts", [])):
        return False
    return any(public_key(row.get("key", "")) == key
               and (int(row.get("expirationTimeUsec", 0)) == 0
                    or int(row["expirationTimeUsec"]) > now * 1_000_000)
               for row in profile.get("sshPublicKeys", {}).values())


def firewall_hint(data):
    for rule in data.get("firewalls", []):
        if rule.get("disabled") or rule.get("direction") != "INGRESS":
            continue
        paths = rule.get("allowed", [])
        allows_ssh = any(item.get("IPProtocol") == "all" or (
            item.get("IPProtocol") in {"tcp", "6"} and (
                not item.get("ports") or any(int(port.split("-")[0]) <= 22 <= int(port.split("-")[-1])
                                             for port in item["ports"]))) for item in paths)
        ranges = rule.get("sourceRanges", [])
        if allows_ssh and any(IAP_V4.subnet_of(IPv4Network(net, strict=False)) for net in ranges if ":" not in net):
            return "可见覆盖 IAP 来源的 TCP 22 允许规则，最终结果以 IAP 握手为准"
    return "未见覆盖完整 IAP 来源的 TCP 22 VPC 允许规则，请核对 nic0 的有效规则和上级策略"


def gcloud_client():
    from authorize import SDK_LIB
    sdk = SDK_LIB.parent
    command = [(sdk / "platform/bundledpython/python.exe").as_posix(), (SDK_LIB / "gcloud.py").as_posix()]
    if not all(Path(path).is_file() and re.fullmatch(r"[A-Za-z0-9_./:\\-]+", path) for path in command):
        raise PreflightError("找不到项目绑定的 Cloud SDK，或 SDK 安装路径无法安全传给 Windows OpenSSH")
    return command


def user_environment():
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("CLOUDSDK_")}
    env.update(CLOUDSDK_CORE_DISABLE_PROMPTS="1", CLOUDSDK_CORE_DISABLE_FILE_LOGGING="1",
               CLOUDSDK_CORE_LOG_HTTP="0")
    return env


def gcloud_output(client, env, *args):
    run = subprocess.run([*client, *args], env=env, check=False, capture_output=True, timeout=20)
    if run.returncode:
        raise PreflightError("无法读取指定 Google 用户的 Cloud SDK 配置或登录令牌，请在本地完成 gcloud auth login")
    return run.stdout.decode("utf-8").strip()


def user_token(client, env, account):
    config = json.loads(gcloud_output(client, env, "config", "list", "--format=json"))
    for key in ("access_token_file", "credential_file_override", "impersonate_service_account", "disable_credentials"):
        if str(config.get("auth", {}).get(key, "")).lower() not in {"", "false", "none"}:
            raise PreflightError("当前 Cloud SDK 配置含凭据覆盖或身份模拟，请改用连接者的直接用户配置")
    token = gcloud_output(client, env, "auth", "print-access-token", f"--account={account}", "--quiet")
    if not re.fullmatch(r"[A-Za-z0-9._~-]+", token):
        raise PreflightError("Cloud SDK 未返回有效的用户令牌")
    return token


def owner_preflight(plan, launch_id, inventory):
    profile, name, evidence, zone = lifecycle._binding(plan, launch_id, inventory)
    target, _ = lifecycle._target_paths(zone, evidence)
    with gce._session(evidence.project) as session:
        deadline = monotonic() + 35
        vm = lifecycle._owned_pair(session, profile, name, evidence, zone, deadline)
        network, subnet = gce._network_paths(gce._project_path(evidence.project), profile.region)
        nics = vm.get("networkInterfaces", [])
        ip = gce._running_ip(vm)
        if (not ip or len(nics) != 1 or gce._path(nics[0].get("network")) != network
                or gce._path(nics[0].get("subnetwork")) != subnet
                or nics[0].get("accessConfigs") or nics[0].get("ipv6AccessConfigs") or vm.get("serviceAccounts")):
            raise PreflightError("未确认原虚拟机处于预设私网运行状态，或实例服务账号已变更")
        detail = gce._read(session, deadline, "原实例 SSH 元数据", gce.COMPUTE + target,
                           params={"fields": "id,metadata(items(key,value))"})
        if detail.get("id") != evidence.instance_id:
            raise PreflightError("SSH 元数据与原实例 ID 不匹配")
        project = gce._read(session, deadline, "项目登录元数据", gce.COMPUTE + gce._project_path(evidence.project),
                            params={"fields": "id,selfLink,commonInstanceMetadata(items(key,value))"})
        if gce._path(project.get("selfLink")) != gce._project_path(evidence.project):
            raise PreflightError("项目登录元数据与已绑定项目不匹配")
        try:
            fw = gce._request(session, "GET", gce.COMPUTE + target + "/getEffectiveFirewalls", deadline,
                              params={"networkInterface": "nic0"})
            hint = firewall_hint(fw)
        except (gce._ApiError, ValueError):
            hint = "未能读取 nic0 有效防火墙，请核对 compute.instances.getEffectiveFirewalls 或请管理员核对"
    instance = metadata(detail, "metadata")
    defaults = metadata(project, "commonInstanceMetadata")
    return evidence, profile, ip, target, instance, {**defaults, **instance}, project.get("id"), hint


def login_preflight(user, args, target, instance, effective, project):
    key = key_file(args.identity.with_name(args.identity.name + ".pub"))
    if flag(effective, "enable-oslogin"):
        if flag(effective, "enable-oslogin-certificates") or flag(effective, "enable-oslogin-sk"):
            raise PreflightError("当前 OS Login 要求签名证书或硬件安全密钥，请使用已批准的对应登录流程")
        deadline = monotonic() + 25
        iom = gce._read(user, deadline, "连接者 OS Login 权限", gce.COMPUTE + target + "/testIamPermissions",
                        method="POST", json={"permissions": LOGIN_PERMISSIONS})
        if not set(LOGIN_PERMISSIONS).intersection(iom.get("permissions", [])):
            raise PreflightError("连接者缺少原实例 OS Login 权限，请核对 roles/compute.osLogin")
        login = gce._read(user, deadline, "连接者 OS Login Profile",
                          f"https://oslogin.googleapis.com/v1beta/users/{quote(args.account, safe='')}/loginProfile",
                          params={"projectId": project})
        if not profile_key(login, args.user, key, time()):
            raise PreflightError("未在连接者 OS Login Profile 找到匹配的 Linux 用户名及有效公钥")
        return "OS Login 公钥已登记，连接时仍由访客系统执行授权及适用的二次验证"
    if not instance_key(instance, args.user, key, time()):
        raise PreflightError("OS Login 未启用，原实例 ssh-keys 没有匹配的用户及有效公钥")
    return "原实例 ssh-keys 已登记指定用户公钥，访客代理和 SSH 服务仍待握手验证"


def iap_hint(user, project_number, zone, instance_id):
    if not gce._numeric_id(project_number):
        return "无法取得项目编号来预检 IAP 权限，以实际 IAP 握手为准"
    resource = f"projects/{project_number}/iap_tunnel/zones/{zone}/instances/{instance_id}"
    permission = "iap.tunnelInstances.accessViaIAP"
    try:
        response = gce._request(user, "POST", f"https://iap.googleapis.com/v1/{resource}:testIamPermissions",
                                monotonic() + 10, json={"permissions": [permission]})
    except gce._ApiError as error:
        if error.disabled:
            return "IAP API 当前不可用，请由管理员核对是否启用"
        return "未能直接核对原实例 IAP 授权，请核对该用户的目标级 tunnelResourceAccessor 和端口条件"
    if permission in response.get("permissions", []):
        return "连接者的原实例 IAP 权限已读到，端口和访问条件仍由握手判定"
    return "未读到 IAP 访问权限，若使用 destination.port 等条件，以实际 IAP 握手为准"


def ssh_command(ssh, client, account, username, project, zone, instance_id, identity, known_hosts):
    # The GA SDK forwards the supplied target directly with an explicit zone. Avoid SSH percent substitutions.
    proxy = subprocess.list2cmdline([*client, "compute", "start-iap-tunnel", instance_id, "22",
                                     "--listen-on-stdin", f"--project={project}", f"--zone={zone}",
                                     f"--account={account}", "--quiet"])
    alias = f"gce-{instance_id}"
    known_hosts = known_hosts.as_posix().replace("%", "%%")
    options = [f"ProxyCommand={proxy}", f"HostKeyAlias={alias}", "StrictHostKeyChecking=yes",
               f'UserKnownHostsFile="{known_hosts}"', "GlobalKnownHostsFile=NUL", "CheckHostIP=no",
               "UpdateHostKeys=no", "IdentitiesOnly=yes", "ForwardAgent=no", "ClearAllForwardings=yes",
               "PreferredAuthentications=publickey,keyboard-interactive", "ConnectTimeout=25"]
    return [str(ssh), "-F", "NUL", "-i", str(identity),
            *[arg for option in options for arg in ("-o", option)], f"{username}@{alias}"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("launch_id", help="原申请任务 UUID")
    parser.add_argument("plan_id", help="原申请计划 ID")
    parser.add_argument("--account", required=True, help="IAP 连接者 Google 用户")
    parser.add_argument("--user", required=True, help="已登记的 Debian 登录账号")
    parser.add_argument("--identity", type=Path, required=True, help="本地私钥路径，旁边应有 .pub")
    parser.add_argument("--host-key", type=Path, required=True, help="经可信通道获取的原 VM 主机公钥文件")
    parser.add_argument("--connect", action="store_true", help="预检后打开 SSH 会话")
    args = parser.parse_args()
    try:
        if sys.platform != "win32" or not EMAIL.fullmatch(args.account) or not USERNAME.fullmatch(args.user):
            raise PreflightError("请在 Windows 使用有效的 Google 邮箱和 Linux 用户名")
        profile = gce.resolve_plan(args.plan_id)
        if profile is None:
            raise PreflightError("原申请计划不在允许范围")
        inventory = json.loads((OWNER / "inventory.json").read_text(encoding="utf-8-sig"))
        plan = gce._option(profile, "ready")
        evidence, profile, ip, target, instance, effective, number, hint = owner_preflight(plan, args.launch_id, inventory)
        print(f"原实例和启动盘已核对，内网 IP {ip}，架构 {profile.architecture}。{hint}", flush=True)
        if not args.identity.is_file():
            raise PreflightError("找不到连接者本地私钥")
        host_key = key_file(args.host_key)
        client, env = gcloud_client(), user_environment()
        token = user_token(client, env, args.account)
        from server import requests
        with requests.Session() as user:
            user.headers.update(Authorization=f"Bearer {token}")
            user.auth = lambda request: request
            print(iap_hint(user, number, profile.zone, evidence.instance_id), flush=True)
            print(login_preflight(user, args, target, instance, effective, evidence.project), flush=True)
        print("已载入可信主机公钥，SSH 连接时将验证该公钥", flush=True)
        if not args.connect:
            return 0
        # Read both immutable IDs again after the user's credential checks.
        current, _, _, _, current_metadata, current_effective, _, _ = owner_preflight(plan, args.launch_id, inventory)
        if current != evidence:
            raise PreflightError("原申请执行端凭据已改变，请重新核对")
        ssh_flags = ("enable-oslogin", "enable-oslogin-certificates", "enable-oslogin-sk", "enable-oslogin-2fa")
        if (any(flag(effective, key) != flag(current_effective, key) for key in ssh_flags)
                or instance.get("ssh-keys") != current_metadata.get("ssh-keys")):
            raise PreflightError("SSH 登录配置在预检后已改变，请重新核对")
        ssh = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
        if not ssh.is_file():
            raise PreflightError("系统 OpenSSH 客户端未安装")
        with tempfile.TemporaryDirectory(prefix="gcp-iap-") as temp:
            known = Path(temp) / "known_hosts"
            known.write_text(f"gce-{evidence.instance_id} {' '.join(host_key)}\n", encoding="ascii")
            command = ssh_command(ssh, client, args.account, args.user, evidence.project, profile.zone,
                                  evidence.instance_id, args.identity.resolve(), known)
            return subprocess.run(command, env=env, check=False).returncode
    except PreflightError as error:
        print(str(error), file=sys.stderr)
    except (gce._Check, gce._ControlError) as error:
        print(str(error), file=sys.stderr)
    except (lifecycle.EvidenceError, OSError, KeyError, ValueError, TypeError, AttributeError, subprocess.SubprocessError):
        print("无法完成私网 SSH 预检，请核对原执行端证据、Google API 和本地文件", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
