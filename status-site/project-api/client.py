"""Project consumer CLI for the v1 forced-command SSH endpoint."""

import argparse
import json
import re
import subprocess
import sys


def exchange(ssh_config, host, project, operation, arguments):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}", host):
        raise ValueError("Use a configured SSH host alias")
    frame = {"version": "v1", "operation": operation, "arguments": arguments}
    answer = subprocess.run(
        ["ssh", "-F", ssh_config, "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
         "-o", "ClearAllForwardings=yes", "-o", "ConnectTimeout=7", host],
        input=json.dumps(frame).encode("ascii") + b"\n", capture_output=True, check=True, timeout=25,
    )
    data = json.loads(answer.stdout)
    if (not isinstance(data, dict) or data.get("version") != "v1" or data.get("project") != project
            or type(data.get("ok")) is not bool):
        raise ValueError("Unexpected project API response")
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ssh-config", required=True)
    parser.add_argument("--host", required=True)
    parser.add_argument("--project", required=True, help="Expected project ID in the server response")
    sub = parser.add_subparsers(dest="operation", required=True)
    catalog = sub.add_parser("catalog")
    catalog.add_argument("--provider", choices=("colab", "gcp", "oci"), default=argparse.SUPPRESS)
    catalog.add_argument("--plan-id", dest="planId", default=argparse.SUPPRESS)
    sub.add_parser("applications")
    sub.add_parser("job").add_argument("id")
    sub.add_parser("handoff").add_argument("launchId")
    preview = sub.add_parser("preview")
    preview.add_argument("--request-id", dest="requestId", required=True)
    preview.add_argument("provider", choices=("colab", "gcp", "oci"))
    preview.add_argument("--plan-id", dest="planId", default=argparse.SUPPRESS)
    release_preview = sub.add_parser("release-preview")
    release_preview.add_argument("--request-id", dest="requestId", required=True)
    release_preview.add_argument("launchId")
    for action in ("apply", "release"):
        write = sub.add_parser(action)
        write.add_argument("--request-id", dest="requestId", required=True)
        write.add_argument("--confirmed", action="store_true", required=True)
        if action == "apply":
            write.add_argument("previewId")
            write.add_argument("planId")
        else:
            write.add_argument("launchId")
            write.add_argument("--preview-id", dest="previewId", default=argparse.SUPPRESS)
            write.add_argument("--confirmed-deletion", dest="confirmedDeletion", action="store_true", default=argparse.SUPPRESS)
    args = parser.parse_args()
    arguments = vars(args).copy()
    transport = {field: arguments.pop(field) for field in ("ssh_config", "host", "project", "operation")}
    try:
        result = exchange(**transport, arguments=arguments)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Project API transport failed ({type(error).__name__}).", file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
