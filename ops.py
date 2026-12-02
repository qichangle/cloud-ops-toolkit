# /// script
# requires-python = "==3.12.*"
# dependencies = ["oci==2.193.0", "google-colab-cli==0.8.0"]
# ///
"""Run isolated project checks; cloud writes and production releases are separate commands."""
import argparse
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SITE = ROOT / "status-site"
SUITES = {
    "owner": SITE / "owner",
    "workers": SITE / "owner/standalone",
    "project-api": SITE / "project-api",
    "backup": SITE / "backup",
    "push": SITE / "webpush",
    "t3-usage": SITE / "owner/t3_usage",
    "cc-switch": SITE / "owner/cc_switch_usage",
    "oci-access": ROOT / "vps-ops/oci-access",
}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("check", "demo", "list"))
    parser.add_argument("modules", nargs="*")
    args = parser.parse_args()
    if any(key not in SUITES for key in args.modules):
        parser.error("unknown module; use list")
    if args.modules and args.action != "check":
        parser.error("suite names are only used with check")
    if args.action == "list":
        for key, path in SUITES.items():
            print(key, path.relative_to(ROOT))
        return
    if sys.version_info[:2] != (3, 12):
        parser.error("run with uv run --script ops.py")
    if args.action == "demo":
        subprocess.run([sys.executable, "-B", str(SITE / "project-api/demo.py")], check=True)
        return
    if args.action == "check":
        for key in args.modules or SUITES:
            pattern = "test_*.py"
            if not list(SUITES[key].glob(pattern)):
                parser.error(f"no tests for {key}")
            print(f"Checking {key}", flush=True)
            top = ["-t", str(SITE)] if key == "push" else []
            subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", str(SUITES[key]), "-p", pattern, *top],
                           cwd=ROOT, check=True)

if __name__ == "__main__":
    main()
