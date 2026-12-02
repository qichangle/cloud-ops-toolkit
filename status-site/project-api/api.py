"""Project-scoped v1 adapter for the existing owner provisioning queue."""

from contextlib import closing, contextmanager
import json
from pathlib import Path
import re
import sqlite3
import time
from uuid import UUID

import jobs
import launch_catalog
from manage import RequestError


VERSION = "v1"
PROJECT = re.compile(r"[a-z0-9][a-z0-9-]{0,61}")
SSH_ALIAS = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}")
GCP_ZONE_SUFFIX = re.compile(r"-([a-z]+-[a-z]+[0-9]+-[a-z])$")
VERIFICATION_TTL = 30 * 60
PREVIEW, APPLY, RELEASE = jobs.LAUNCH_PREVIEW, jobs.LAUNCH_CONFIRM, jobs.LAUNCH_STOP
RELEASE_PREVIEW = "release-preview"
GCP_RELEASE = all(hasattr(jobs, name) for name in ("RELEASE_PREVIEW", "release_preview_target", "gcp_stop_target"))
OPERATIONS = {
    "catalog": set(), "job": {"id"}, "applications": set(), "handoff": {"launchId"},
    "preview": {"requestId", "provider"},
    "apply": {"requestId", "previewId", "planId", "confirmed"},
    "release": {"requestId", "launchId", "confirmed"},
    RELEASE_PREVIEW: {"requestId", "launchId"},
}
OPTIONAL = {"catalog": {"provider", "planId"}, "preview": {"planId"}, "release": {"previewId", "confirmedDeletion"}}
MUTATIONS = {"preview": PREVIEW, "apply": APPLY, "release": RELEASE, RELEASE_PREVIEW: RELEASE_PREVIEW}
PROVIDERS = {
    "colab": {"use": "operator_colab_cli", "release": "queue_supported",
              "verifyRelease": "同一 OAuth 账号回读原申请会话已不活动，检查 CLI 别名和计费。"},
    "gcp": {"use": "operator_private_ssh", "release": "preview_and_confirmation_required" if GCP_RELEASE else "manual_required",
            "verifyRelease": "按项目、区、实例 ID 和 owner-job 标签核验。控制台删除后检查启动盘和保留磁盘。停机只停止计算计费。"},
    "oci": {"use": "operator_private_ssh", "release": "manual_required",
            "verifyRelease": "按凤凰城隔间、实例 OCID 和 owner-job 标签核验。终止后检查启动卷与其他保留资源。"},
}


def queue_connection(*, read_only):
    mode = "ro" if read_only else "rw"
    db = sqlite3.connect(Path(jobs.DB).resolve().as_uri() + f"?mode={mode}", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    if read_only:
        db.execute("PRAGMA query_only = ON")
    return db


@contextmanager
def write_queue():
    with closing(queue_connection(read_only=False)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        yield db


def initialize():
    # Called only by an operator with an existing owner queue. Even the initial open is read-only.
    with closing(queue_connection(read_only=True)) as db:
        db.execute("SELECT id, kind, payload, preview_id, result FROM jobs LIMIT 0")
    with write_queue() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS project_api_v1_jobs (
            job_id TEXT PRIMARY KEY REFERENCES jobs(id), project TEXT NOT NULL,
            verified_at INTEGER, ssh_alias TEXT, reclaimed_at INTEGER, bound_at INTEGER NOT NULL
        )""")
        db.execute("CREATE INDEX IF NOT EXISTS project_api_v1_project ON project_api_v1_jobs(project)")


def owned_row(db, project, job_id, *, kind=None):
    row = db.execute("""SELECT jobs.*, scope.verified_at, scope.ssh_alias, scope.reclaimed_at
        FROM jobs JOIN project_api_v1_jobs AS scope ON scope.job_id = jobs.id
        WHERE jobs.id = ? AND scope.project = ?""", (job_id, project)).fetchone()
    if row is None or (kind is not None and row["kind"] != kind):
        raise RequestError(404, "not_found")
    return row


def bind(db, project, job_id, now):
    db.execute("INSERT INTO project_api_v1_jobs (job_id, project, bound_at) VALUES (?, ?, ?)",
               (job_id, project, now))


def bind_existing(project, launch_id):
    with write_queue() as db:
        launch = db.execute("SELECT * FROM jobs WHERE id = ?", (launch_id,)).fetchone()
        if launch is None or launch["kind"] != APPLY or launch["status"] != "succeeded":
            raise RequestError(404, "successful_launch_not_found")
        scope = db.execute("SELECT project FROM project_api_v1_jobs WHERE job_id = ?", (launch_id,)).fetchone()
        if scope is None:
            bind(db, project, launch_id, int(time.time()))
        elif scope["project"] != project:
            raise RequestError(409, "ownership_conflict")


def release_rows(db, launch_id):
    return db.execute("""SELECT * FROM jobs WHERE kind = ? AND json_extract(payload, '$.launchId') = ?
        ORDER BY created DESC, rowid DESC""", (RELEASE, launch_id))


def release_state(db, launch_id, now):
    states = [jobs.public_job(row, now)["status"] for row in release_rows(db, launch_id)]
    if "succeeded" in states:
        return "released_at_readback"
    if any(status in ("queued", "running") for status in states):
        return "release_pending"
    if states:
        return "reconcile_required"
    return "none_recorded"


def verify_use(project, launch_id, ssh_alias, colab_session=None):
    with write_queue() as db:
        now = int(time.time())
        row = owned_row(db, project, launch_id, kind=APPLY)
        provider = json.loads(row["payload"])["provider"]
        if (row["status"] != "succeeded" or row["reclaimed_at"] is not None
                or release_state(db, launch_id, now) != "none_recorded"):
            raise RequestError(409, "launch_not_available")
        if provider == "colab":
            if (ssh_alias is not None or colab_session != identity(provider, launch_id, None)["sessionName"]
                    or "executor" not in row.keys() or row["executor"] not in ("windows", "colab")):
                raise RequestError(400, "verified_colab_session_required")
        elif colab_session is not None or not isinstance(ssh_alias, str) or not SSH_ALIAS.fullmatch(ssh_alias):
            raise RequestError(400, "invalid_ssh_alias")
        # Existing column holds the operator-verified alias. Older Colab attestations had no alias.
        db.execute("UPDATE project_api_v1_jobs SET verified_at = ?, ssh_alias = ? WHERE job_id = ?",
                   (now, colab_session if provider == "colab" else ssh_alias, launch_id))


def record_reclaimed(project, launch_id):
    with write_queue() as db:
        row = owned_row(db, project, launch_id, kind=APPLY)
        if row["status"] not in ("succeeded", "failed", "expired") or not row["attempts"]:
            raise RequestError(409, "launch_not_available")
        now = int(time.time())
        if release_state(db, launch_id, now) == "release_pending":
            raise RequestError(409, "release_pending")
        db.execute("UPDATE project_api_v1_jobs SET reclaimed_at = COALESCE(reclaimed_at, ?) WHERE job_id = ?",
                   (now, launch_id))


def public_job(db, project, row, now):
    source = jobs.public_job(row, now)
    result = source["result"]
    job = {k: source[k] for k in ("id", "kind", "provider", "planId", "status", "attempts",
                                 "createdAt", "updatedAt", "expiresAt")}
    for field in ("previewId", "launchId"):
        link = source.get(field)
        if link and db.execute("SELECT 1 FROM project_api_v1_jobs WHERE job_id = ? AND project = ?",
                               (link, project)).fetchone():
            job[field] = link
    if result:
        job["result"] = {key: result[key] for key in ("ok", "summary")}
        if row["kind"] in (RELEASE_PREVIEW, RELEASE) and source["provider"] == "gcp":
            job["result"].update({key: result[key] for key in ("releaseState", "releaseEligible", "releaseExpiresAt")
                                  if key in result})
        if row["kind"] == PREVIEW and source["status"] == "succeeded":
            job["previewExpiresAt"] = source["previewExpiresAt"]
            job["result"]["plans"] = [{key: plan[key] for key in ("id", "label", "cost", "status", "reason")}
                                      for plan in result.get("plans", [])]
    if source.get("releaseInspectable"):
        job["releaseInspectable"] = True
    return job


def identity(provider, launch_id, plan_id):
    suffix = UUID(launch_id).hex
    if provider == "colab":
        return {"sessionName": f"cloudops-{suffix}"}
    if provider == "oci":
        return {"instanceName": f"owner-vm-{suffix}", "region": "us-phoenix-1",
                "availabilityDomain": "AD-2", "ownerJob": launch_id}
    result = {"instanceName": f"owner-{suffix}", "ownerJob": launch_id}
    zone = GCP_ZONE_SUFFIX.search(plan_id)
    if zone:
        result["zone"] = zone[1]
    return result


def handoff(db, project, launch_id, now, grants):
    row = owned_row(db, project, launch_id, kind=APPLY)
    job = public_job(db, project, row, now)
    provider = job["provider"]
    manual = row["reclaimed_at"]
    cleanup = "operator_verified_reclaimed" if manual is not None else release_state(db, launch_id, now)
    if cleanup != "none_recorded":
        use_state = cleanup
    elif job["status"] != "succeeded":
        use_state = ("reconcile_required" if job["attempts"] and job["status"] in ("failed", "expired")
                     else "launch_not_available")
    elif row["verified_at"] is None or (provider == "colab" and not row["ssh_alias"]):
        use_state = "operator_verification_required"
    elif now >= row["verified_at"] + VERIFICATION_TTL:
        use_state = "verification_expired"
    else:
        use_state = "operator_verified"
    use = {"method": PROVIDERS[provider]["use"], "status": use_state}
    if use_state == "operator_verified":
        use.update(verifiedAt=jobs.timestamp(row["verified_at"]),
                   validUntil=jobs.timestamp(row["verified_at"] + VERIFICATION_TTL))
        if provider == "colab":
            use.update(sessionName=row["ssh_alias"], executor=row["executor"] if "executor" in row.keys() else None)
        elif row["ssh_alias"]:
            use["sshAlias"] = row["ssh_alias"]
    release = {"capability": PROVIDERS[provider]["release"], "state": cleanup,
               "authorized": (provider == "colab" or (provider == "gcp" and GCP_RELEASE)) and "release" in grants,
               "verify": PROVIDERS[provider]["verifyRelease"]}
    if provider == "gcp" and GCP_RELEASE:
        release["previewAuthorized"] = RELEASE_PREVIEW in grants
    if manual is not None:
        release["verifiedAt"] = jobs.timestamp(manual)
    expected = {} if provider == "colab" and job["status"] != "succeeded" else identity(provider, launch_id, job["planId"])
    return {"launch": job, "expectedIdentity": expected,
            "use": use, "release": release}


def enqueue(project, action, fields):
    fields = dict(fields)
    deletion_given = "confirmedDeletion" in fields
    deletion = fields.pop("confirmedDeletion", None)
    if action == RELEASE_PREVIEW and not GCP_RELEASE:
        raise RequestError(409, "manual_release_required")
    kind, job_id, target = jobs.enqueue_request({"kind": MUTATIONS[action], **fields})
    with write_queue() as db:
        now = int(time.time())
        if getattr(jobs, "QUEUE_PAUSE", Path("/run/cloudops-queue-release.paused")).exists():
            raise RequestError(503, "queue_maintenance")
        # Validate ancestry before either returning any receipt or mutating the queue.
        if kind == APPLY:
            owned_row(db, project, target["previewId"], kind=PREVIEW)
        elif kind in (RELEASE_PREVIEW, RELEASE):
            original = owned_row(db, project, target["launchId"], kind=APPLY)
            provider = json.loads(original["payload"])["provider"]
            if provider == "gcp" and GCP_RELEASE:
                if kind == RELEASE:
                    if "previewId" not in target or deletion is not True:
                        raise RequestError(400, "release_preview_and_double_confirmation_required")
                    preview = owned_row(db, project, target["previewId"], kind=RELEASE_PREVIEW)
                    if json.loads(preview["payload"]).get("launchId") != target["launchId"]:
                        raise RequestError(404, "not_found")
            elif kind != RELEASE or provider != "colab":
                raise RequestError(409, "manual_release_required")
            elif "previewId" in target or deletion_given:
                raise RequestError(400, "invalid_job")

        if db.execute("""SELECT 1 FROM jobs LEFT JOIN project_api_v1_jobs AS scope ON scope.job_id = jobs.id
            WHERE jobs.id = ? AND scope.project IS NOT ?""", (job_id, project)).fetchone():
            raise RequestError(409, "request_id_conflict")
        existing = jobs.existing_job(db, kind, job_id, target, now)
        if existing is not None:
            try:
                scoped = owned_row(db, project, existing["id"], kind=kind)
            except RequestError:
                raise RequestError(409, "request_or_preview_conflict") from None
            return public_job(db, project, scoped, now)

        expires = now + jobs.TTL[kind]
        if kind == PREVIEW:
            for row in db.execute("""SELECT * FROM jobs WHERE kind = ? AND status IN ('queued','running')
                AND json_extract(payload, '$.provider') = ? AND json_extract(payload, '$.planId') IS ?""",
                                  (PREVIEW, target["provider"], target.get("planId"))):
                if jobs.public_job(row, now)["status"] in ("queued", "running"):
                    raise RequestError(409, "provider_preview_busy")
        elif kind == APPLY:
            target, deadline = jobs.launch_payload(db, target, now)
            expires = min(expires, deadline)
        else:
            if original["reclaimed_at"] is not None:
                raise RequestError(409, "operator_verified_reclaimed")
            if kind == RELEASE_PREVIEW:
                target = jobs.release_preview_target(db, target)
                for row in db.execute("""SELECT * FROM jobs WHERE kind = ? AND status IN ('queued','running')
                    AND json_extract(payload, '$.launchId') = ?""", (kind, target["launchId"])):
                    if jobs.public_job(row, now)["status"] in ("queued", "running"):
                        raise RequestError(409, "release_preview_busy")
            elif provider == "gcp":
                target, deadline = jobs.gcp_stop_target(db, target, now)
                expires = min(expires, deadline)
            else:
                target = jobs.stop_payload(db, target)
                state = release_state(db, target["launchId"], now)
                if state in ("released_at_readback", "release_pending"):
                    raise RequestError(409, state)

        db.execute("""INSERT INTO jobs (id, kind, payload, status, created, updated, expires, available, preview_id)
            VALUES (?, ?, ?, 'queued', ?, ?, ?, ?, ?)""",
                   (job_id, kind, json.dumps(target), now, now, expires, now, target.get("previewId")))
        bind(db, project, job_id, now)
        jobs.record(db, job_id, now, "queued" if kind in (PREVIEW, RELEASE_PREVIEW) else "confirmed")
        return public_job(db, project, owned_row(db, project, job_id), now)


def dispatch(project, grants, request):
    if not isinstance(request, dict) or set(request) != {"version", "operation", "arguments"}:
        raise RequestError(400, "invalid_request")
    if request["version"] != VERSION:
        raise RequestError(400, "unsupported_version")
    action, fields = request["operation"], request["arguments"]
    if (not isinstance(action, str) or action not in OPERATIONS or not isinstance(fields, dict)
            or not OPERATIONS[action] <= fields.keys() <= OPERATIONS[action] | OPTIONAL.get(action, set())):
        raise RequestError(400, "invalid_operation_or_arguments")
    if action in MUTATIONS:
        if action not in grants:
            raise RequestError(403, "operation_not_granted")
        return {"job": enqueue(project, action, fields)}
    if action == "catalog":
        plans = None
        providers = PROVIDERS
        if "provider" in fields:
            provider = fields["provider"]
            if not isinstance(provider, str) or provider not in PROVIDERS:
                raise RequestError(400, "invalid_provider")
            providers = {provider: PROVIDERS[provider]}
        if "planId" in fields:
            plan_id = fields["planId"]
            if not jobs.valid_provision_id(plan_id):
                raise RequestError(404, "plan_not_found")
            supports = getattr(launch_catalog, "supports", lambda *_: False)
            providers = {p: details for p, details in providers.items() if supports(p, plan_id)}
            if not providers:
                raise RequestError(404, "plan_not_found")
            if len(providers) > 1:
                raise RequestError(409, "plan_provider_required")
            plans = [{"id": plan_id, "status": "ready"}]
        return {"providers": {p: {**details, "catalog": launch_catalog.presentation(p, plans)}
                              for p, details in providers.items()}, "grants": sorted(grants),
                "launchActions": {"gcpRelease": GCP_RELEASE}}
    if fields:
        job_id = jobs.canonical_uuid(next(iter(fields.values())))
        if job_id is None:
            raise RequestError(400, "invalid_job_id")
    with closing(queue_connection(read_only=True)) as db:
        db.execute("BEGIN")
        now = int(time.time())
        if action == "job":
            return {"job": public_job(db, project, owned_row(db, project, job_id), now)}
        if action == "handoff":
            return handoff(db, project, job_id, now, grants)
        rows = db.execute("""SELECT jobs.* FROM jobs JOIN project_api_v1_jobs AS scope ON scope.job_id = jobs.id
            WHERE scope.project = ? AND jobs.kind = ? ORDER BY jobs.created DESC, jobs.rowid DESC LIMIT 51""",
                          (project, APPLY)).fetchall()
        return {"applications": [public_job(db, project, row, now) for row in rows[:50]],
                "truncated": len(rows) > 50}
