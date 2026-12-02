"""Bounded collectors and workers for the private Phoenix Google/Colab services."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
import tempfile
import time
from uuid import UUID


HERE = Path(__file__).resolve()
LIMIT = 48 * 1024
TASK_TIMEOUT = 130
SAMPLE_TIMEOUT = 40
CHECK_TIMEOUT = 48
CHECK_INTERVAL = 45
AUTH_VALIDITY = 120
POLL_INTERVAL = 2
KINDS = {
    "google": {"launch-preview", "launch-confirm", "release-preview", "launch-stop", "gcp-start", "gcp-stop"},
    "colab": {"launch-preview", "launch-confirm", "launch-stop", "refresh-colab"},
}
LOG = logging.getLogger("cloudops-cloud-a1")


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _dump(value):
    return json.dumps(value, ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n"


def _save(path, value, mode):
    stage = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
            stage = Path(stream.name)
            os.fchmod(stream.fileno(), mode)
            stream.write(_dump(value))
            stream.flush()
            os.fsync(stream.fileno())
        stage.replace(path)
        fd = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)


def _uuid(value):
    try:
        parsed = UUID(value)
        return bool(parsed.int and str(parsed) == value)
    except (AttributeError, TypeError, ValueError):
        return False


def _failed(summary, *, retryable=False):
    return {"ok": False, "summary": summary, "retryable": retryable}


def _sample(provider):
    if provider == "colab":
        import colab_query
        metrics = colab_query.metrics()
        return {"status": metrics["status"], "metrics": metrics}

    from google_auth import AuthorizationRequired
    import google_query

    try:
        return google_query.sample()
    except AuthorizationRequired:
        return {"status": "authorization-required"}


def _run(provider, action, timeout, data=None):
    try:
        proc = subprocess.run([sys.executable, "-B", str(HERE), provider, action],
                              input=_dump(data), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                              check=True, timeout=timeout)
        result = json.loads(proc.stdout)
        if isinstance(result, dict):
            return result
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {}


def snapshot(provider):
    directory = Path(f"/var/lib/cloudops-{provider}-snapshot")
    path = directory / f"{provider}.json"
    with (directory / ".snapshot.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return None
        previous_success = None
        try:
            previous_success = json.loads(path.read_text(encoding="ascii")).get("lastSuccessAt")
            datetime.fromisoformat(previous_success)
        except (OSError, AttributeError, TypeError, ValueError):
            previous_success = None
        sample = _run(provider, "_sample", SAMPLE_TIMEOUT)
        at = _now()
        status = sample.get("status", "unavailable")
        if provider == "google":
            fields = {"inventory": sample.get("inventory"), "allowance": sample.get("allowance")}
        else:
            fields = {"metrics": sample.get("metrics")}
        document = {"schemaVersion": 1, "status": status, "updatedAt": at,
                    "lastSuccessAt": at if status == "ok" else previous_success, **fields}
        _save(path, document, 0o640)
    return status


def _check(provider):
    if provider == "colab":
        import colab_provision
        result = colab_provision._main("options", [])
        if result.get("status") == "ok" and (result.get("balance") is None or result.get("devices") is None):
            return {"colabGrant": "unavailable"}
        return {"colabGrant": {"ok": "ok", "permission": "authorization-required"}.get(
            result.get("status"), "unavailable")}

    import google_query
    from google_auth import AuthorizationRequired

    try:
        return google_query.check()
    except AuthorizationRequired:
        return {"powerIam": "authorization-required", "launchPlans": {}}


def _authorization(provider):
    result = _run(provider, "_check", CHECK_TIMEOUT)
    if provider == "colab":
        return {"ok": "ready", "authorization-required": "authorization-required"}.get(
            result.get("colabGrant"), "unavailable")
    power = result.get("powerIam")
    plans = result.get("launchPlans", {})
    if power == "ok" and plans.get("ready", 0) > 0:
        return "ready"
    if power in {"authorization-required", "permission"} or plans.get("permission", 0) > 0:
        return "authorization-required"
    return "unavailable"


def _activation(provider):
    try:
        metadata = Path(f"/etc/cloudops-{provider}/enable-jobs").lstat()
    except OSError:
        return None
    if stat.S_ISREG(metadata.st_mode) and metadata.st_uid == 0 and not metadata.st_mode & 0o022:
        return f"{metadata.st_dev}:{metadata.st_ino}:{metadata.st_mtime_ns}:{metadata.st_ctime_ns}"
    return None


class Authorization:
    """A grant for one activation. The check thread is the only writer."""

    def __init__(self, provider, activation):
        self.provider = provider
        self.activation = activation
        self.valid_until = float("-inf")

    def ready(self):
        return (_activation(self.provider) == self.activation
                and time.monotonic() < self.valid_until)

    def refresh(self):
        if _activation(self.provider) != self.activation:
            return
        # Count freshness from the start so check/heartbeat latency cannot
        # extend the claim window. The broker also has its own heartbeat TTL.
        deadline = time.monotonic() + AUTH_VALIDITY
        try:
            status = _authorization(self.provider)
        except (AttributeError, KeyError, OSError, TypeError, ValueError):
            status = "unavailable"
        if status != "ready":
            self.valid_until = float("-inf")
        if _activation(self.provider) != self.activation or time.monotonic() >= deadline:
            return
        try:
            ack = exchange(self.provider, {"action": "heartbeat", "authorization": status,
                                           "activation": self.activation})
            if ack.get("ok") is not True:
                raise ValueError("A1 authorization heartbeat rejected")
        except (OSError, ValueError):
            self.valid_until = float("-inf")
            LOG.warning("A1 authorization heartbeat did not finish")
            return
        if status == "ready":
            self.valid_until = deadline


def execute(provider, job):
    kind = job["kind"]
    if kind not in KINDS[provider] or not _uuid(job.get("id")):
        return _failed("A1 作业目标无效")
    if datetime.fromisoformat(job["expiresAt"]).timestamp() <= time.time():
        return _failed("作业已过期")

    if kind == "refresh-colab":
        status = snapshot(provider)
        if status == "ok":
            return {"ok": True, "summary": "A1 已刷新 Colab 算力、会话和可申请机型"}
        if status == "authorization-required":
            return _failed("A1 的 Colab 授权未就绪")
        return _failed("A1 暂未刷新 Colab 数据", retryable=True)

    google_inventory = {}
    if provider == "google":
        import google_auth
        import gcp_control
        import gcp_provision as adapter

        try:
            google_inventory = google_auth.inventory()
        except google_auth.AuthorizationRequired:
            return _failed("A1 的 Google 项目绑定未就绪")
        if kind in gcp_control.ACTIONS:
            if job.get("confirmed") is not True:
                return _failed("Google 作业缺少有效的实例确认")
            result = gcp_control.execute(job, google_inventory)
            return {**result, "retryable": result.get("summary") == gcp_control.UNCONFIRMED}
    else:
        import colab_provision as adapter

    if job.get("provider") != ("gcp" if provider == "google" else "colab"):
        return _failed("A1 执行端与作业提供商不匹配")
    if kind == "launch-preview":
        selected = job.get("planId")
        if provider == "colab":
            import colab_query
            plans = colab_query.options()
            if selected is not None:
                plans = [plan for plan in plans if plan["id"] == selected]
            # The read OAuth grant is separately checked from the CLI's write grant.
            if any(plan["status"] == "ready" for plan in plans) and _check(provider)["colabGrant"] != "ok":
                for plan in plans:
                    if plan["status"] == "ready":
                        plan.update(status="permission", reason="A1 的 Colab 操作授权未就绪")
        else:
            plans = (adapter.options(google_inventory, plan_id=selected) if selected is not None
                     else adapter.options(google_inventory))
        if not plans:
            return _failed("A1 未能核对所选申请配置")
        return {"ok": True, "summary": "A1 已核对申请配置", "plans": plans}
    plan = job.get("plan")
    if (not isinstance(plan, dict) or plan.keys() != adapter.OPTION_FIELDS
            or plan.get("id") != job.get("planId") or plan.get("status") != "ready"):
        return _failed("申请或释放作业目标无效")
    if kind == "release-preview" and provider == "google":
        if job.get("executor") != "google" or not _uuid(job.get("launchId")):
            return _failed("Google 回收预检与原执行端不匹配")
        return adapter.inspect(plan, job["launchId"], google_inventory)
    if job.get("confirmed") is not True:
        return _failed("申请或释放作业缺少有效确认")
    if kind == "launch-confirm" and _uuid(job.get("previewId")):
        return adapter.launch(plan, job["id"], google_inventory)
    if kind == "launch-stop" and _uuid(job.get("launchId")):
        if provider == "colab":
            return adapter.stop(plan, job["launchId"], google_inventory)
        if job.get("executor") == "google" and _uuid(job.get("previewId")):
            preview = job.get("releasePreview")
            if (not isinstance(preview, dict) or type(preview.get("expiresAt")) is not int
                    or time.time() >= preview["expiresAt"]):
                return _failed("Google 回收预览已过期或缺失")
            return adapter.stop(plan, job["launchId"], google_inventory, preview=preview, release_job_id=job["id"])
    return _failed("申请或释放目标无效")


def exchange(provider, message):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(8)
        client.connect(f"/run/cloudops-{provider}-jobs.sock")
        client.sendall(_dump(message))
        with client.makefile("rb") as stream:
            raw = stream.readline(LIMIT + 1)
    if len(raw) > LIMIT or not raw.endswith(b"\n"):
        raise ValueError("Invalid queue response")
    response = json.loads(raw)
    if not isinstance(response, dict):
        raise ValueError("Invalid queue response")
    return response


def _finish(provider, pending, report):
    ack = exchange(provider, report)
    if ack.get("ok") is True or ack.get("error") == "lease_closed":
        pending.unlink()
    else:
        LOG.warning("A1 queue rejected a result")


def cycle(provider, pending, authorization):
    if pending.exists():
        _finish(provider, pending, json.loads(pending.read_text(encoding="ascii")))
        return
    if authorization is None or not authorization.ready():
        return

    claim = exchange(provider, {"action": "poll"})
    if claim.get("ok") is not True:
        raise ValueError("Queue poll failed")
    job = claim.get("job")
    if job is None:
        return
    lease = claim.get("lease")
    if (not isinstance(job, dict) or not _uuid(job.get("id")) or job.get("status") != "running"
            or job.get("executor") != provider
            or job.get("kind") not in KINDS[provider] or not isinstance(lease, str)
            or not re.fullmatch(r"[a-f0-9]{64}", lease)):
        raise ValueError("Invalid lease")
    if datetime.fromisoformat(claim["leaseUntil"]).timestamp() - time.time() < TASK_TIMEOUT + 15:
        return
    if _activation(provider) != authorization.activation:
        result = _failed("A1 管理员启用状态已变化，本次未提交")
    elif not authorization.ready():
        result = _failed("A1 当前授权未就绪，本次未提交", retryable=True)
    else:
        result = _run(provider, "_job", TASK_TIMEOUT, job)
    if type(result.get("ok")) is not bool or not isinstance(result.get("summary"), str):
        result = _failed("A1 未确认作业结果，请核对服务商状态")
    report = {"action": "finish", "id": job["id"], "lease": lease, "ok": result["ok"],
              "summary": " ".join(result["summary"].split())[:250],
              "retryable": result.get("retryable") is True and not result["ok"]}
    if result["ok"] and job["kind"] == "launch-preview":
        report["plans"] = result["plans"]
    if provider == "google" and job["kind"] in {"release-preview", "launch-stop"}:
        if isinstance(result.get("status"), str):
            report["releaseState"] = result["status"]
        if (job["kind"] == "release-preview" and result["ok"] and result.get("status") == "ready"
                and isinstance(result.get("releasePreview"), dict)):
            report["releasePreview"] = result["releasePreview"]
    _save(pending, report, 0o600)
    _finish(provider, pending, report)


def worker(provider):
    pending = Path(os.environ["STATE_DIRECTORY"]) / "pending.json"
    authorization = None
    checking = None
    next_check = float("-inf")
    with ThreadPoolExecutor(max_workers=1) as checks:
        while True:
            try:
                current = _activation(provider)
                if current is None:
                    authorization = None
                elif authorization is None or current != authorization.activation:
                    authorization = Authorization(provider, current)
                    next_check = float("-inf")
                if checking is not None and checking.done():
                    completed, checking = checking, None
                    completed.result()
                if authorization is not None and checking is None and time.monotonic() >= next_check:
                    next_check = time.monotonic() + CHECK_INTERVAL
                    checking = checks.submit(authorization.refresh)
                cycle(provider, pending, authorization)
            except (KeyError, OSError, TypeError, ValueError):
                LOG.warning("A1 queue exchange did not finish")
            time.sleep(POLL_INTERVAL)


def main(provider, action):
    if action == "_sample":
        return _sample(provider)
    if action == "_job":
        return execute(provider, json.load(sys.stdin))
    if action == "--check":
        return _run(provider, "_check", CHECK_TIMEOUT) or {"status": "unavailable"}
    if action == "_check":
        return _check(provider)
    if action == "--snapshot":
        return {"status": snapshot(provider) or "busy"}
    if action == "--worker":
        return worker(provider)
    raise ValueError("Invalid command")


if __name__ == "__main__":
    try:
        provider, action = sys.argv[1:]
        if provider not in KINDS:
            raise ValueError("Invalid provider")
        logging.basicConfig(level=logging.WARNING, format="%(message)s")
        sys.stdout.buffer.write(_dump(main(provider, action)))
    except Exception:
        raise SystemExit("A1 provider command did not complete") from None
