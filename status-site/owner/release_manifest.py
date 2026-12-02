"""Run under the shared release lock. Record only artifacts owned by this release."""
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile

STATE = Path("/var/lib/cloudops-portal-releases/hashes.json")
PAGES = Path("/srv/cloudops-portal/current")


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else "-"


def save(path, values):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(values, sort_keys=True).encode())
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)


def run(action, backup):
    last = json.loads(STATE.read_bytes()) if STATE.exists() else {}
    receipt = backup / "prior-hashes.json"
    if action == "check":
        baseline = json.loads(Path("baseline").read_bytes())
        overrides = Path("overrides").read_text().splitlines()
        prior = {}
        rows = []
        bootstrap = Path("bootstrap").exists()
        if bootstrap and Path("page-list").exists() and PAGES.exists():
            raise ValueError("bootstrap requires an empty portal destination")

        def expected(name, target, fallback):
            live = digest(Path(target))
            prior[target] = live
            if bootstrap and live == "-":
                return "-"
            return fallback if name in overrides else last.get(target, fallback)

        for line in Path("map").read_text().splitlines():
            name, target, group, mode, old, new = line.split()
            old = expected(name, target, old)
            if prior[target] not in (old, new):
                raise ValueError(f"unreviewed change: {target}")
            rows.append(f"{name} {target} {group} {mode} {old} {new}\n")
        Path("map").write_text("".join(rows))
        if Path("page-list").exists():
            partial = Path("clone-current").exists()
            subset = {row.split()[0]: row.split()[1] for row in Path("page-map").read_text().splitlines()} if partial else {}
            wanted = set(Path("page-list").read_text().splitlines())
            check = set(wanted)
            if not partial:
                check.update(str(p.relative_to(PAGES)) for p in PAGES.rglob("*") if p.is_file())
                prefix = str(PAGES) + "/"
                check.update(p[len(prefix):] for p in last if p.startswith(prefix) and last[p] != "-")
            rows = []
            for name in sorted(check):
                target = str(PAGES / name)
                old = expected(name, target, subset.get(name, baseline.get(target, "-")))
                new = digest(Path("pages") / name)
                if prior[target] != old and (name not in wanted or prior[target] != new):
                    raise ValueError(f"unreviewed page change: {name}")
                rows.append(f"{name} {old} {new}\n")
            if partial:
                Path("page-map").write_text("".join(rows))
        save(receipt, prior)
    elif action in ("commit", "restore"):
        prior = json.loads(receipt.read_bytes())
        if action == "restore":
            changed = {line.split()[1] for line in (backup / "installed").read_text().splitlines()}
            prior = {k: v for k, v in prior.items() if k in changed or k.startswith(str(PAGES) + "/")}
        values = {key: digest(Path(key)) for key in prior}
        if action == "restore" and values != prior:
            raise ValueError("restored files differ from pre-release hashes")
        save(STATE, {**last, **values})
    else:
        raise ValueError(action)


if __name__ == "__main__":
    run(sys.argv[1], Path(sys.argv[2]))
