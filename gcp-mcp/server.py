"""Expose selected Google-hosted MCP tools to Codex over stdio."""

from functools import lru_cache
import json
import sys

from authorize import SCOPES, SDK_LIB, STATE

sys.path[:0] = [str(SDK_LIB), str(SDK_LIB / "third_party")]
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
import requests


PROTOCOL = "2026-07-28"
SERVICES = {
    "compute": {
        "get_instance_basic_info", "list_instances", "list_machine_types",
        "get_disk_basic_info", "list_disks", "list_instance_attached_disks",
    },
    "cloudbilling": {
        "get_billing_account", "list_billing_accounts", "get_project_billing_info",
        "list_project_billing_info", "list_billing_account_prices", "get_price",
    },
}


class CallError(Exception):
    """An error whose text is safe to return to the MCP client."""


def quota_project(arguments):
    project = arguments.get("project")
    name = arguments.get("name", "")
    if not project and isinstance(name, str) and name.startswith("projects/"):
        project = name.split("/")[1]
    if not project:
        setting = STATE / "quota-project.txt"
        if setting.is_file():
            project = setting.read_text(encoding="utf-8-sig").strip()
    return project


@lru_cache(maxsize=1)
def credentials():
    credential_file = STATE / "application_default_credentials.json"
    if not credential_file.is_file():
        raise CallError("Google Cloud read-only OAuth authorization is pending.")
    auth = Credentials.from_authorized_user_file(credential_file)
    if set(auth.scopes or ()) != set(SCOPES):
        raise CallError("The stored OAuth credential does not match the configured read-only scopes.")
    return auth


def google_request(service, method, params=None):
    params = {**(params or {}), "_meta": {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL,
        "io.modelcontextprotocol/clientInfo": {"name": "oci-project-gcp-mcp", "version": "1.0"},
    }}
    headers = {"Accept": "application/json", "MCP-Protocol-Version": PROTOCOL, "Mcp-Method": method}
    if method == "tools/call":
        headers["Mcp-Name"] = params["name"]
        auth = credentials()
        if not auth.valid:
            auth.refresh(Request())
        headers["Authorization"] = "Bearer " + auth.token
        project = quota_project(params["arguments"])
        if project:
            headers["X-Goog-User-Project"] = project

    response = requests.post(
        f"https://{service}.googleapis.com/mcp", headers=headers, timeout=20,
        allow_redirects=False,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
    )
    try:
        payload = response.json()
    except ValueError:
        raise CallError(f"Google {service} MCP returned HTTP {response.status_code} with no JSON result.")
    if response.status_code != 200 or "error" in payload:
        error = payload.get("error", {})
        status = error.get("status") or error.get("code") or response.status_code
        reasons = [entry.get("reason") for entry in error.get("details", []) if isinstance(entry, dict)]
        reasons = [reason for reason in reasons if isinstance(reason, str) and reason.isidentifier()]
        detail = f" ({', '.join(reasons)})" if reasons else ""
        raise CallError(f"Google {service} MCP rejected {method}: {status}{detail}.")
    return payload["result"]


@lru_cache(maxsize=None)
def listed_tools(service):
    upstream = google_request(service, "tools/list")["tools"]
    return [tool for tool in upstream if tool["name"] in SERVICES[service]
            and tool.get("annotations", {}).get("readOnlyHint") is True]


def handle(service, method, params):
    if method == "initialize":
        version = params.get("protocolVersion")
        if version not in {"2025-03-26", "2025-06-18", "2025-11-25"}:
            version = "2025-11-25"
        return {"protocolVersion": version, "capabilities": {"tools": {}},
                "serverInfo": {"name": f"google-{service}-readonly", "version": "1.0"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": listed_tools(service)}
    if method == "tools/call":
        name = params["name"]
        if name not in SERVICES[service] or name not in {tool["name"] for tool in listed_tools(service)}:
            raise CallError("This Google Cloud tool is outside the project's read-only tool set.")
        return google_request(service, method, {"name": name, "arguments": params.get("arguments", {})})
    if method in {"prompts/list", "resources/list"}:
        return {method.split("/")[0]: []}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    raise CallError("Method not supported by the Google Cloud project connection.")


def serve(service):
    for line in sys.stdin.buffer:
        message_id = None
        try:
            message = json.loads(line)
            if "id" not in message:
                continue
            message_id = message["id"]
            result = {"result": handle(service, message["method"], message.get("params") or {})}
        except CallError as error:
            result = {"error": {"code": -32000, "message": str(error)}}
        except Exception as error:
            result = {"error": {"code": -32603, "message": f"Google Cloud request failed ({type(error).__name__})."}}
        print(json.dumps({"jsonrpc": "2.0", "id": message_id, **result}), flush=True)


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in SERVICES:
        sys.exit("Select compute or cloudbilling.")
    serve(sys.argv[1])
