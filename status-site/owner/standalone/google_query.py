"""Project the A1 service account's Google Cloud inventory and allowance."""

from time import monotonic

from cloud_inventory import gcp_resources, gcp_storage
from gcp_allowance import allowance
from gcp_control import COMPUTE
import google_auth


POWER_PERMISSIONS = ("compute.instances.get", "compute.instances.start", "compute.instances.stop",
                     "compute.zoneOperations.get")


def _read(http, deadline, url, *, body=None, **params):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    with http.request("GET" if body is None else "POST", url, params=params, json=body,
                      timeout=min(5, remaining), allow_redirects=False) as response:
        if response.status_code in {401, 403}:
            raise google_auth.AuthorizationRequired
        if response.status_code != 200:
            raise ValueError("Google API read failed")
        value = response.json()
        if not isinstance(value, dict):
            raise ValueError("Unexpected Google API response")
        return value


def sample():
    account = google_auth.inventory()["accounts"][0]
    project = account["project"]
    endpoint = f"{COMPUTE}/compute/v1/projects/{project}"
    inventory = {"vms": None, "billingEnabled": None, "storage": None}
    checks = []
    with google_auth.session(project) as http:
        deadline = monotonic() + 16

        def query(url, **params):
            return _read(http, deadline, url, **params)

        def instances():
            rows = gcp_resources(query, endpoint, "instances", "id,name,status,zone,machineType")
            return [{"id": str(vm["id"]), "name": vm["name"], "state": vm["status"],
                     "spec": vm["machineType"].rsplit("/", 1)[-1], "location": vm["zone"].rsplit("/", 1)[-1]}
                    for vm in rows]

        for key, read in (("vms", instances), ("storage", lambda: gcp_storage(query, endpoint))):
            try:
                inventory[key] = read()
                checks.append("ok")
            except google_auth.AuthorizationRequired:
                checks.append("authorization-required")
            except Exception:
                checks.append("unavailable")

        detail = allowance(account, inventory, read_only_session=http)
        inventory["billingEnabled"] = detail["billing"]["value"]

    if checks == ["ok", "ok"]:
        status = "ok" if type(inventory["billingEnabled"]) is bool else "partial"
    elif "ok" in checks or type(inventory["billingEnabled"]) is bool:
        status = "partial"
    else:
        status = "authorization-required" if "authorization-required" in checks else "unavailable"
    return {"status": status, "inventory": inventory, "allowance": detail}


def check():
    from collections import Counter
    from gcp_provision import options

    inventory = google_auth.inventory()
    project = inventory["accounts"][0]["project"]
    with google_auth.session(project) as http:
        response = _read(http, monotonic() + 8,
                         f"https://cloudresourcemanager.googleapis.com/v3/projects/{project}:testIamPermissions",
                         body={"permissions": list(POWER_PERMISSIONS)})
    power = set(POWER_PERMISSIONS) <= set(response.get("permissions", []))
    plans = dict(Counter(item["status"] for item in options(inventory)))
    return {"powerIam": "ok" if power else "permission", "launchPlans": plans}
