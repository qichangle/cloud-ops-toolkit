"""Check the phone-policy ABI before replacing files or starting the live service."""
import argparse
import ast
from pathlib import Path


def check(root, backup=None):
    changed = set()
    if backup:
        changed = {line.split()[1] for line in (backup / "installed").read_text().splitlines()}
    for name in ("device.py", "device_access.py", "policy-runtime.py"):
        path = root / name
        if str(path) in changed:
            path = backup / name
        tree = ast.parse(path.read_bytes(), filename=str(path))
        if name == "policy-runtime.py":
            continue
        if not any(isinstance(s, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "PHONE_POLICY_ABI"
                   for t in s.targets) and isinstance(s.value, ast.Constant) and type(s.value.value) is int
                   and s.value.value == 1 for s in tree.body):
            raise ValueError(f"Incompatible phone policy in {path.name}; release blocked")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("backup", type=Path, nargs="?")
    args = parser.parse_args()
    check(args.root, args.backup)
