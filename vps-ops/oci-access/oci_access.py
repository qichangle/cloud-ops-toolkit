"""Connect to a verified owner-panel OCI VM through the registered A1 jump host."""

import argparse
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import json
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from uuid import UUID


HERE = Path(__file__).resolve().parent
HOSTS = HERE.parent / "hosts.ssh"
REGION = "us-phoenix-1"
RFC1918 = tuple(map(IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
FIXED = {"hostname": "hostname", "system": "uname -srm", "prepare-dir": "mkdir -p -- oci-work"}
INSTANCE = re.compile(r"ocid1\.instance\.oc1\.(?:phx|us-phoenix-1)\.[a-z0-9]+")
FILENAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
KEY = re.compile(r"[A-Za-z0-9+/]+={0,2}")


class Blocked(Exception):
    pass


def run(program, args, **kwargs):
    executable = shutil.which(program)
    if executable is None:
        raise Blocked("openssh_tool_missing")
    return subprocess.run([executable, *args], **kwargs)


def live(job=None):
    command = "sudo -n /opt/cloudops-oci-provision/bin/python -B -"
    if job:
        if str(UUID(job)) != job or not UUID(job).int:
            raise Blocked("invalid_job_uuid")
        command += " " + job
    proc = run("ssh", ["-F", str(HOSTS), "-T", "cloud-ops-origin", command],
               input=(HERE / "probe_a1.py").read_bytes(), capture_output=True, timeout=60)
    if proc.returncode:
        raise Blocked("a1_pinned_ssh_or_readonly_probe_failed")
    return json.loads(proc.stdout)


def private_ip(evidence):
    vnics = evidence.get("vnics") or {}
    if vnics.get("status") != "ok":
        raise Blocked("primary_vnic_read_" + str(vnics.get("status", "unavailable")))
    primary = [v for v in vnics.get("items", []) if v.get("primary") is True]
    if (len(primary) != 1 or primary[0].get("state") != "ATTACHED"
            or primary[0].get("connectionStatus") != "ok" or primary[0].get("publicIp")):
        raise Blocked("primary_private_vnic_not_verified")
    ip = IPv4Address(primary[0].get("privateIp"))
    if not any(ip in pool for pool in RFC1918):
        raise Blocked("private_ipv4_outside_rfc1918")
    return str(ip)


def verified_target(job, instance, handoff):
    if not INSTANCE.fullmatch(instance):
        raise Blocked("invalid_instance_ocid")
    evidence = live(job)
    if evidence.get("status") != "matched":
        raise Blocked("lifecycle_" + str(evidence.get("status", "unknown")))
    if (evidence["jobId"], evidence["instanceId"], evidence["region"]) != (job, instance, REGION):
        raise Blocked("instance_job_region_mismatch")
    if evidence["state"] != "RUNNING":
        raise Blocked("instance_not_running")
    address = private_ip(evidence)
    if handoff:
        prior = json.loads(handoff.read_text(encoding="utf-8"))
        if ((prior.get("jobId"), prior.get("instanceId"), prior.get("region")) != (job, instance, REGION)
                or private_ip(prior) != address):
            raise Blocked("handoff_binding_changed")
    alias = "oci-vm-" + sha256((job + "\0" + instance).encode("ascii")).hexdigest()
    return address, alias, evidence["loginKey"]


def public_key(raw):
    fields = raw.strip().split(maxsplit=2)
    if len(raw.strip().splitlines()) != 1 or len(fields) < 2 or not KEY.fullmatch(fields[1]):
        raise Blocked("invalid_public_key")
    return " ".join(fields[:2])


def pin(host_key, expected):
    line = public_key(host_key.read_text(encoding="ascii"))
    if not line.startswith("ssh-ed25519 "):
        raise Blocked("trusted_ed25519_host_key_required")
    keygen = run("ssh-keygen", ["-lf", str(host_key), "-E", "sha256"], capture_output=True, timeout=10)
    fields = keygen.stdout.decode("ascii", errors="replace").split()
    if keygen.returncode or len(fields) < 2 or fields[1] != expected:
        raise Blocked("host_fingerprint_mismatch")
    return line


def config_path(path):
    value = path.resolve().as_posix()
    if any(char in value for char in ('"', "%", "\n", "\r")):
        raise Blocked("unsupported_ssh_config_path")
    return f'"{value}"'


def write_config(directory, address, alias, key, identity):
    known = directory / "known_hosts"
    known.write_text(f"{alias} {key}\n", encoding="ascii")
    settings = directory / "ssh_config"
    settings.write_text(f"""Host owner-oci-vm
    HostName {address}
    Port 22
    User ubuntu
    ProxyJump cloud-ops-origin
    HostKeyAlias {alias}
    HostKeyAlgorithms ssh-ed25519
    IdentityFile {config_path(identity)}
    IdentityAgent none
    IdentitiesOnly yes
    StrictHostKeyChecking yes
    UserKnownHostsFile {config_path(known)}
    GlobalKnownHostsFile none
    CheckHostIP no
    UpdateHostKeys no
    ForwardAgent no
    ForwardX11 no
    PasswordAuthentication no
    KbdInteractiveAuthentication no
    BatchMode yes
    ConnectTimeout 7

""" + HOSTS.read_text(encoding="utf-8"), encoding="utf-8")
    return settings


def fingerprint(value):
    if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", value):
        raise argparse.ArgumentTypeError("Expected a SHA256 OpenSSH fingerprint")
    return value


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "preflight", "shell", "exec", "upload", "download"))
    parser.add_argument("--job")
    parser.add_argument("--instance")
    parser.add_argument("--handoff", type=Path)
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--host-key", type=Path)
    parser.add_argument("--host-fingerprint", type=fingerprint)
    parser.add_argument("--command", choices=tuple(FIXED))
    parser.add_argument("--file", type=Path)
    parser.add_argument("--remote")
    args = parser.parse_args()
    if args.action == "status":
        data = live()
        print(json.dumps({key: data.get(key) for key in ("status", "visibleVms", "eligibleJobs")}))
        return 0 if data.get("status") == "scope_read" else 1
    if not args.job or not args.instance:
        parser.error("--job and --instance are required")
    if args.action == "exec" and not args.command:
        parser.error("exec requires --command")
    if args.action in ("upload", "download") and (not args.file or not FILENAME.fullmatch(args.remote or "")):
        parser.error("transfer requires --file and a plain --remote filename")
    address, alias, login_key = verified_target(args.job, args.instance, args.handoff)
    if not args.identity:
        raise Blocked("local_login_identity_required")
    keygen = run("ssh-keygen", ["-y", "-P", "", "-f", str(args.identity.resolve(strict=True))],
                 capture_output=True, timeout=10)
    if keygen.returncode or public_key(keygen.stdout.decode("ascii")) != public_key(login_key):
        raise Blocked("local_login_key_mismatch_or_encrypted")
    if not args.host_key or not args.host_fingerprint:
        raise Blocked("trusted_host_public_key_and_fingerprint_required")
    host_key = pin(args.host_key, args.host_fingerprint)
    if args.action == "preflight":
        print('{"status":"verified_prerequisites","a1":"pinned_ssh","targetSsh":"not_attempted"}')
        return 0
    with TemporaryDirectory(prefix="oci-access-") as work:
        settings = write_config(Path(work), address, alias, host_key, args.identity)
        common = ["-F", str(settings), "-o", "LogLevel=ERROR"]
        if args.action == "shell":
            return run("ssh", [*common, "owner-oci-vm"]).returncode
        if args.action == "exec":
            return run("ssh", [*common, "-T", "owner-oci-vm", FIXED[args.command]]).returncode
        remote = "owner-oci-vm:oci-work/" + args.remote
        if args.action == "upload":
            local = args.file.resolve(strict=True)
            if not local.is_file():
                raise Blocked("upload_requires_regular_file")
            return run("scp", [*common, str(local), remote]).returncode
        # Transfer to a temporary destination; refuse to overwrite the operator's local file.
        local = args.file.resolve()
        if local.exists():
            raise Blocked("download_target_already_exists")
        stage = Path(work) / "download"
        code = run("scp", [*common, remote, str(stage)]).returncode
        if not code:
            with stage.open("rb") as incoming, local.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing)
        return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Blocked as error:
        print(json.dumps({"status": str(error)}))
        raise SystemExit(1)
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        print('{"status":"input_or_connection_unverified"}')
        raise SystemExit(1)
