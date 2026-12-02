"""Wait for and process owner jobs from the pinned Windows SSH route."""

import json
from importlib import import_module
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time

from jobs import (DNS, DNS_APPLY, DNS_FIELDS, DNS_PREVIEW, LAUNCH_CONFIRM, LAUNCH_PREVIEW, LAUNCH_STOP, POWER,
                  PROVIDERS, PROVISION, REFRESH, REFRESH_COLAB, RELEASE_PREVIEW, RELEASE_STATES, TOKEN,
                  TTL, canonical_uuid, dns_name,
                  dns_target, epoch, valid_plan, valid_provision_plan, valid_provision_plans, valid_target)


HERE = Path(__file__).resolve().parent
SSH = (
    "ssh.exe", "-F", str(HERE.parents[1] / "vps-ops" / "hosts.ssh"),
    "-o", "BatchMode=yes", "cloud-ops-origin",
    "sudo -n -u cloudops-device /usr/bin/python3 -B /usr/local/lib/cloudops-device/device.py job-worker",
)
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def exchange(message, timeout=25):
    answer = subprocess.run(
        SSH, input=json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n",
        capture_output=True, check=True, timeout=timeout, creationflags=NO_WINDOW,
    )
    response = json.loads(answer.stdout)
    if not isinstance(response, dict):
        raise ValueError("Invalid worker response")
    return response


def refresh():
    try:
        subprocess.run(
            [sys.executable, "-B", str(HERE / "collect.py"), "--publish"],
            cwd=HERE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=130, creationflags=NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return {"ok": False, "summary": "清单同步未完成，会在有效期内重试", "retryable": True}
    return {"ok": True, "summary": "已发布本轮账户与域名采集结果"}


def failed(summary):
    return {"ok": False, "summary": summary, "retryable": False}


def refresh_colab():
    from resource_collector import publish, read_colab

    sample = read_colab()
    if sample.get("status") != "ok":
        return failed("Colab 查询失败，请核对本机授权")
    try:
        publish({"mode": "colab-only", "updated": sample["at"], "colab": {"account-1": sample}})
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return {"ok": False, "summary": "Colab 数据未能发布，会在有效期内重试", "retryable": True}
    return {"ok": True, "summary": "已刷新 Colab 算力、会话和可申请机型"}


def domain_is_registered(job, inventory):
    matches = [row for row in inventory["domains"] if dns_name(row.get("name")) == job["domain"]]
    return len(matches) == 1 and matches[0].get("account") == job["domainAccount"]


def provision(job, inventory):
    provider = job.get("provider")
    if not isinstance(provider, str) or provider not in PROVIDERS:
        return failed("申请服务商无效")
    adapter = import_module(provider + "_provision")
    if job["kind"] == LAUNCH_PREVIEW:
        plan_id = job.get("planId")
        if provider in {"gcp", "oci"} and plan_id:
            plans = adapter.options(inventory, plan_id=plan_id)
        else:
            plans = adapter.options(inventory)
            if plan_id:
                plans = [plan for plan in plans if plan.get("id") == plan_id]
        if not valid_provision_plans(plans):
            return failed("未能核对可申请配置")
        return {"ok": True, "summary": "已刷新申请配置", "plans": plans}
    plan = job.get("plan")
    if not valid_provision_plan(plan) or plan["id"] != job.get("planId"):
        return failed("申请或释放作业目标无效")
    launch_id = canonical_uuid(job.get("launchId"))
    if job["kind"] == RELEASE_PREVIEW and provider == "gcp":
        if job.get("executor") != "windows" or not launch_id:
            return failed("Google 回收预检与原执行端不匹配")
        return adapter.inspect(plan, launch_id, inventory)
    if job.get("confirmed") is not True:
        return failed("申请或释放作业缺少有效确认")
    if job["kind"] == LAUNCH_CONFIRM and plan["status"] == "ready" and canonical_uuid(job.get("previewId")):
        return adapter.launch(plan, job["id"], inventory)
    if job["kind"] == LAUNCH_STOP and launch_id:
        if provider == "colab":
            return adapter.stop(plan, launch_id, inventory)
        if provider == "gcp" and job.get("executor") == "windows" and canonical_uuid(job.get("previewId")):
            preview = job.get("releasePreview")
            if (not isinstance(preview, dict) or type(preview.get("expiresAt")) is not int
                    or time.time() >= preview["expiresAt"]):
                return failed("Google 回收预览已过期或缺失")
            return adapter.stop(plan, launch_id, inventory, preview=preview, release_job_id=job["id"])
    return failed("申请或释放目标无效")


def dispatch(job):
    kind = job["kind"]
    if kind == REFRESH:
        return refresh()
    if kind == REFRESH_COLAB:
        return refresh_colab()

    inventory = json.loads((HERE / "inventory.json").read_text(encoding="utf-8"))
    if kind in PROVISION:
        return provision(job, inventory)
    if kind in POWER:
        if job.get("confirmed") is not True or not valid_target(job):
            return failed("Google 作业缺少有效的实例确认")
        import gcp_control

        result = gcp_control.execute(job, inventory)
        if result.get("summary") == getattr(gcp_control, "UNCONFIRMED", None) and result.get("ok") is False:
            result = {**result, "retryable": True}
        return result
    if kind in DNS:
        record = {key: job.get(key) for key in DNS_FIELDS}
        if dns_target(record) != record or not domain_is_registered(job, inventory):
            return failed("DNS 作业与本机域名登记不符")
        if (kind == DNS_APPLY and (job.get("confirmed") is not True
                                  or not canonical_uuid(job.get("previewId"))
                                  or not valid_plan(job.get("planId")))):
            return failed("DNS 作业缺少有效确认或预览")
        from domain_control import execute_dns

        return execute_dns(job, inventory)
    return failed("作业类型无效")


def report_for(job, lease):
    try:
        result = dispatch(job) if time.time() < epoch(job["expiresAt"]) else failed("作业已过期")
        ok = result["ok"]
        summary = " ".join(result["summary"].split())
        if type(ok) is not bool or not summary or not summary.isprintable():
            raise ValueError("Invalid adapter result")
        may_retry = job["kind"] not in {LAUNCH_CONFIRM, LAUNCH_STOP, RELEASE_PREVIEW}
        report = {"action": "finish", "id": job["id"], "lease": lease, "ok": ok,
                  "summary": summary[:250], "retryable": may_retry and not ok and result.get("retryable") is True}
        if job["kind"] == DNS_PREVIEW and ok:
            if not valid_plan(result.get("planId")):
                raise ValueError("Missing preview plan")
            report["planId"] = result["planId"]
        if job["kind"] == LAUNCH_PREVIEW and ok:
            if not valid_provision_plans(result.get("plans")):
                raise ValueError("Invalid launch preview")
            report["plans"] = result["plans"]
        if job.get("provider") == "gcp" and job["kind"] in {RELEASE_PREVIEW, LAUNCH_STOP}:
            state = result.get("status")
            if isinstance(state, str) and state in RELEASE_STATES:
                report["releaseState"] = state
            if (job["kind"] == RELEASE_PREVIEW and ok and state == "ready"
                    and isinstance(result.get("releasePreview"), dict)):
                report["releasePreview"] = result["releasePreview"]
        return report
    except (ImportError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return {"action": "finish", "id": job["id"], "lease": lease,
                **failed("本机工作端未能确认结果，请核对配置及实际状态")}


def save_report(path, report):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(json.dumps(report, ensure_ascii=True).encode("ascii"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def send_report(path):
    response = exchange(json.loads(path.read_bytes()), timeout=12)
    if response.get("ok") is True or response.get("error") == "lease_closed":
        path.unlink(missing_ok=True)
    else:
        raise ValueError("Worker report was not acknowledged")


def run_once(pending, *, wait=0):
    if pending.exists():
        send_report(pending)
    response = exchange({"action": "poll", "wait": wait}, timeout=wait + 13) if wait else exchange({"action": "poll"})
    if wait and response.get("error") == "invalid_worker_request":
        response = exchange({"action": "poll"})
    if response.get("ok") is not True:
        raise ValueError("Worker poll failed")
    job = response.get("job")
    if job is None:
        return False
    lease = response.get("lease")
    if (not isinstance(job, dict) or job.get("status") != "running"
            or not canonical_uuid(job.get("id")) or not isinstance(job.get("kind"), str)
            or job["kind"] not in TTL or not isinstance(lease, str) or not TOKEN.fullmatch(lease)):
        raise ValueError("Invalid job lease")
    # A delayed SSH result must not start work that could outlive its lease.
    if epoch(response["leaseUntil"]) - time.time() < 175:
        return False
    save_report(pending, report_for(job, lease))
    send_report(pending)
    return True


if __name__ == "__main__":
    try:
        pending = Path(os.environ["LOCALAPPDATA"]) / "CloudOpsWorker" / "pending-report.json"
        if run_once(pending, wait=42):
            deadline = time.monotonic() + 35
            for _ in range(2):
                if time.monotonic() >= deadline or not run_once(pending):
                    break
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        sys.exit("Owner job worker could not complete its cycle.")
