"""Optional owner-managed grants for paired phones. A missing policy preserves legacy access."""
from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3

from manage import RequestError

POLICY = Path("/etc/cloudops-device/phone-access.json")
PHONE_POLICY_ABI = 1
GRANT = re.compile(r"(?:subscriptions\.edit|(?:preview|create|release|delete-boot):(oci|gcp|colab)(?:/[a-zA-Z0-9_-]{1,160})?)")


def validate(policy):
    if not isinstance(policy, dict) or set(policy) != {"version", "default", "phones"} or type(policy["version"]) is not int or policy["version"] != 1:
        raise ValueError("invalid policy version or fields")
    phones = policy["phones"]
    if not isinstance(phones, dict) or any(not re.fullmatch("[0-9a-f]{32}", key) for key in phones):
        raise ValueError("invalid phone ID")
    for grants in [policy["default"], *phones.values()]:
        if grants == "owner":
            continue
        if not isinstance(grants, list) or any(not isinstance(g, str) or not GRANT.fullmatch(g) for g in grants):
            raise ValueError("invalid grant")
    return policy


def grants_for(db_path, signature, now):
    with closing(sqlite3.connect(db_path)) as db:
        row = db.execute("SELECT g.kind,p.id FROM grants g LEFT JOIN phones p ON p.session=g.hash "
                         "WHERE g.hash=? AND g.expires>? AND g.kind IN ('session','phone')", (signature, now)).fetchone()
    if not row:
        return frozenset()
    if row[0] == "session":
        return None
    try:
        policy = validate(json.loads(POLICY.read_text(encoding="utf-8")))
    except FileNotFoundError:
        if os.environ.get("CLOUDOPS_REQUIRE_PHONE_POLICY") == "1":
            raise RequestError(503, "device_policy_unavailable") from None
        return None
    except (ValueError, OSError) as exc:
        raise RequestError(503, "device_policy_unavailable") from exc
    if not row[1]:
        return frozenset()
    selected = policy["phones"].get(row[1], policy["default"])
    return None if selected == "owner" else frozenset(selected)


def allows(grants, action, provider=None, resource=None):
    if grants is None:
        return True
    key = f"{action}:{provider}" if provider else action
    return key in grants or (bool(resource) and f"{key}/{resource}" in grants)


def can_cancel(grants):
    return any(g.startswith(("create:", "preview:")) for g in grants)


def require_job(grants, payload, jobs):
    if grants is None:
        return
    if payload.get("kind") == jobs.CANCEL_PENDING and can_cancel(grants):
        return  # The queue checks the submitting device inside its write transaction.
    if payload.get("kind") not in (jobs.LAUNCH_PREVIEW, jobs.LAUNCH_CONFIRM, jobs.LAUNCH_STOP, jobs.RELEASE_PREVIEW):
        raise RequestError(403, "operation_not_granted")
    kind, _, target = jobs.enqueue_request(payload)
    if kind == jobs.LAUNCH_PREVIEW:
        allowed = allows(grants, "preview", target["provider"], target.get("planId"))
    elif kind in (jobs.LAUNCH_CONFIRM, jobs.LAUNCH_STOP, jobs.RELEASE_PREVIEW):
        create = kind == jobs.LAUNCH_CONFIRM
        ref = target["previewId" if create else "launchId"]
        with closing(jobs.connect()) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_api_v1_jobs'").fetchone():
                if db.execute("SELECT 1 FROM project_api_v1_jobs WHERE job_id=?", (ref,)).fetchone():
                    raise RequestError(403, "operation_not_granted")
            row = db.execute("SELECT payload FROM jobs WHERE id=? AND kind=?",
                             (ref, jobs.LAUNCH_PREVIEW if create else jobs.LAUNCH_CONFIRM)).fetchone()
        provider = json.loads(row[0]).get("provider") if row else None
        resource = target["planId"] if create else ref
        action = "create" if create else "release"
        allowed = provider in jobs.PROVIDERS and allows(grants, action, provider, resource)
        if kind == jobs.LAUNCH_STOP and (provider == "gcp" or target.get("releaseMode") == "delete-boot"):
            allowed = allowed and allows(grants, "delete-boot", provider, resource)
    else:
        allowed = False
    if not allowed:
        raise RequestError(403, "operation_not_granted")
