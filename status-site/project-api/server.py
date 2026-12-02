"""One project request per stdin/stdout exchange. Use a project-bound SSH forced command."""

import argparse
import json
import os
from pathlib import Path
import sqlite3
import sys


FRAME_LIMIT = 4096
HERE = Path(__file__).resolve().parent


def unique_fields(pairs):
    attrs = dict(pairs)
    if len(pairs) != len(attrs):
        raise ValueError("Duplicate key")
    return attrs


def response(api, stream, project, grants):
    envelope = {"version": api.VERSION, "project": project}
    try:
        line = stream.readline(FRAME_LIMIT + 1)
        if len(line) > FRAME_LIMIT or not line.endswith(b"\n"):
            raise ValueError("Incomplete project frame")
        request = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
        result = api.dispatch(project, grants, request)
        return {**envelope, "ok": True, **result}
    except api.RequestError as error:
        status, code = error.status, error.code
    except (ValueError, RecursionError):
        status, code = 400, "invalid_request"
    except sqlite3.Error:
        status, code = 503, "queue_unavailable"
    return {**envelope, "ok": False, "status": status, "error": code}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--owner-lib", type=Path, default=HERE.parent / "owner")
    parser.add_argument("--db", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init", help="Install the additive ownership table in the existing queue")
    serve = sub.add_parser("serve")
    serve.add_argument("--project", required=True)
    for operation in ("preview", "apply", "release", "release-preview"):
        serve.add_argument("--allow-" + operation, action="store_true")
    for command in ("bind-existing", "verify-use", "record-reclaimed"):
        operator = sub.add_parser(command)
        operator.add_argument("--project", required=True)
        operator.add_argument("--launch-id", required=True)
        if command == "verify-use":
            operator.add_argument("--ssh-alias")
            operator.add_argument("--colab-session")
    args = parser.parse_args()

    if os.environ.get("SSH_ORIGINAL_COMMAND"):
        parser.error("This endpoint takes a JSON frame on stdin")
    sys.path.insert(1, str(args.owner_lib.resolve()))
    import api

    if args.db is not None:
        api.jobs.DB = args.db
    if args.command != "init" and not api.PROJECT.fullmatch(args.project):
        parser.error("Invalid project ID")
    try:
        if args.command == "serve":
            grants = {op for op in api.MUTATIONS if getattr(args, "allow_" + op.replace("-", "_"))}
            print(json.dumps(response(api, sys.stdin.buffer, args.project, grants), allow_nan=False))
            return 0
        if args.command == "init":
            api.initialize()
        else:
            launch_id = api.jobs.canonical_uuid(args.launch_id)
            if launch_id is None:
                parser.error("Invalid launch UUID")
            if args.command == "bind-existing":
                api.bind_existing(args.project, launch_id)
            elif args.command == "verify-use":
                api.verify_use(args.project, launch_id, args.ssh_alias, args.colab_session)
            else:
                api.record_reclaimed(args.project, launch_id)
    except (api.RequestError, sqlite3.Error) as error:
        print(getattr(error, "code", "queue_unavailable"), file=sys.stderr)
        return 1
    print(json.dumps({"version": api.VERSION, "ok": True}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
