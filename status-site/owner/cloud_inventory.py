"""Collect the owner view's cloud fields using the project's read-only credentials."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import subprocess
import sys



HERE = Path(__file__).resolve().parent
GCP_MCP = str(HERE.parents[1] / "gcp-mcp")
OCI_PYTHON = os.environ.get("CLOUDOPS_OCI_PYTHON", sys.executable)


def gcp_resources(query, endpoint, collection, fields):
    params = {
        "fields": f"nextPageToken,warning,unreachables,items/*/warning,items/*/{collection}({fields})",
        "includeAllScopes": "true",
        "returnPartialSuccess": "true",
    }
    while True:
        page = query(f"{endpoint}/aggregated/{collection}", **params)
        groups = page.get("items", {})
        warnings = [page.get("warning", {})] + [group.get("warning", {}) for group in groups.values()]
        if page.get("unreachables") or any(w.get("code") not in (None, "NO_RESULTS_ON_PAGE") for w in warnings):
            raise ValueError("Incomplete GCP inventory coverage")
        for group in groups.values():
            yield from group.get(collection, [])
        token = page.get("nextPageToken")
        if not token:
            return
        params["pageToken"] = token


def gcp_storage(query, endpoint):
    disks = gcp_resources(query, endpoint, "disks", "id,sizeGb")
    # Use the resource ID once across all pages and scopes, including regional disks.
    sizes = {disk["id"]: int(disk["sizeGb"]) for disk in disks}
    return {"count": len(sizes), "gib": sum(sizes.values()), "scope": "项目内全部可用区及区域 · 持久磁盘"}


def google(account):
    if GCP_MCP not in sys.path:
        sys.path.insert(0, GCP_MCP)
    from server import credentials
    from authorize import SCOPES
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.credentials import Credentials

    project = account["project"]
    result = {"vms": None, "billingEnabled": None, "storage": None}
    try:
        if account.get("credentialFile"):
            auth = Credentials.from_authorized_user_file(account["credentialFile"])
            if set(auth.scopes or ()) != set(SCOPES):
                raise ValueError("Expected the project's read-only scopes")
        else:
            auth = credentials()
    except Exception:
        return result

    endpoint = f"https://compute.googleapis.com/compute/v1/projects/{project}"
    billing_url = f"https://cloudbilling.googleapis.com/v1/projects/{project}/billingInfo"
    with AuthorizedSession(auth, refresh_timeout=12) as session:
        session.headers["X-Goog-User-Project"] = project

        def query(url, **params):
            response = session.get(url, params=params, timeout=(5, 15), allow_redirects=False)
            response.raise_for_status()
            return response.json()

        try:
            enabled = query(billing_url, fields="billingEnabled")["billingEnabled"]
            if isinstance(enabled, bool):
                result["billingEnabled"] = enabled
        except Exception:
            pass

        try:
            machines = gcp_resources(query, endpoint, "instances", "id,name,status,zone,machineType")
            result["vms"] = [
                {"id": str(vm["id"]), "name": vm["name"], "state": vm["status"],
                 "spec": vm["machineType"].rsplit("/", 1)[-1], "location": vm["zone"].rsplit("/", 1)[-1]}
                for vm in machines
            ]
        except Exception:
            pass

        try:
            result["storage"] = gcp_storage(query, endpoint)
        except Exception:
            pass
    return result


def oci_process(args, *, cost_only=False):
    from oci_cost import windows_fields, windows_observation

    observed = datetime.now(timezone.utc)
    fallback = {"vms": None, "storage": None}
    try:
        proc = subprocess.run(
            args,
            capture_output=True, check=True, timeout=40,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        data = json.loads(proc.stdout)
        if isinstance(data, dict):
            if not cost_only:
                return data
            fields = windows_fields(data, None)
            if fields:
                return fields
        status = "invalid_report"
    except subprocess.TimeoutExpired:
        status = "timeout"
    except (OSError, subprocess.SubprocessError):
        status = "query_failed"
    except ValueError:
        status = "invalid_report"
    return windows_observation(status, None, observed) if cost_only else fallback


def cloud(account):
    if account["type"] != "oci":
        return google(account)
    args = [OCI_PYTHON, "-B", str(HERE / "oci_snapshot.py"), account["profile"], account["region"]]
    # Independent process deadlines keep a hung inventory request from erasing official cost.
    with ThreadPoolExecutor(max_workers=2) as pool:
        inventory = pool.submit(oci_process, args)
        cost = oci_process([*args, "--cost-only"], cost_only=True)
        return {**inventory.result(), **cost}
