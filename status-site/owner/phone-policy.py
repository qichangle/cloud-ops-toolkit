"""Validate, install, or restore an operator-selected device policy (Linux root for apply)."""
import argparse
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from contextlib import closing
import time

import device_access


def write_atomic(path, data, gid):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            os.fchown(f.fileno(), 0, gid)
            os.fchmod(f.fileno(), 0o640)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('list', 'check', 'apply', 'init', 'restore', 'restrict-new'))
    parser.add_argument('file', nargs='?', type=Path)
    args = parser.parse_args()
    target = device_access.POLICY
    previous = target.with_suffix('.previous')
    if (args.action in ('apply', 'check')) != bool(args.file):
        parser.error('check and apply require a policy file')
    if args.action in ('list', 'apply'):
        from device import DB
        with closing(sqlite3.connect(Path(DB).as_uri() + '?mode=ro', uri=True)) as db:
            devices = dict(db.execute("SELECT p.id,p.name FROM phones p JOIN grants g ON g.hash=p.session "
                                      "WHERE g.kind='phone' AND g.expires>?", (int(time.time()),)))
        if args.action == 'list':
            print(json.dumps(devices, ensure_ascii=False, indent=2))
            return
    source = previous if args.action == 'restore' else args.file
    data = source.read_bytes() if source else b'{"version":1,"default":[],"phones":{}}\n'
    policy = device_access.validate(json.loads(data))
    if args.action == 'apply' and policy["phones"].keys() - devices.keys():
        parser.error("policy contains an unknown or expired phone ID; use list to check")
    if args.action == 'check':
        return
    import grp
    import fcntl
    gid = grp.getgrnam('cloudops-device').gr_gid
    target.parent.mkdir(mode=0o750, exist_ok=True)
    os.chown(target.parent, 0, gid)
    os.chmod(target.parent, 0o750)
    with (target.parent / '.policy.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == 'restrict-new':
            from device import DB
            current = device_access.validate(json.loads(target.read_bytes()))
            if current["default"] == []:
                return
            with closing(sqlite3.connect(DB)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                ids = db.execute("SELECT p.id FROM phones p JOIN grants g ON g.hash=p.session "
                                 "WHERE g.kind='phone' AND g.expires>?", (int(time.time()),))
                for (identifier,) in ids:
                    current["phones"].setdefault(identifier, current["default"])
                current["default"] = []
                write_atomic(previous, target.read_bytes(), gid)
                write_atomic(target, (json.dumps(current) + '\n').encode(), gid)
            return
        if args.action == 'init' and target.exists():
            device_access.validate(json.loads(target.read_bytes()))
            return
        if args.action == 'restore':
            data = previous.read_bytes()
            device_access.validate(json.loads(data))
        if json.loads(data)["default"] != []:
            parser.error("new phones must default to read-only; grant write operations per device")
        if target.exists() and target.read_bytes() == data:
            return
        if target.exists():
            write_atomic(previous, target.read_bytes(), gid)
        write_atomic(target, data, gid)


if __name__ == '__main__':
    main()
