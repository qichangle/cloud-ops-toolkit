"""Build the private, read-only machine browser data independently of the job queue."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import tempfile

from gcp_catalog import load_catalog
from launch_catalog import COLAB
from oci_shapes import all_preset_details, boot_pricing


def row(provider, key, name, **data):
    result = dict.fromkeys(("region", "zone", "cpu", "cpuMax", "cpuUnit", "memoryGiB", "memoryMaxGiB",
                            "architecture", "gpu", "gpuCount", "computeUsdPerHour", "diskUsdPerMonth",
                            "cuPerHour", "planId"))
    result.update(provider=provider, id=key, name=name, scope="catalog", **data)
    if result["planId"]:
        result["scope"] = "preset"
    return result


def google(path):
    source = load_catalog(path)
    rows = []
    for item in source["rows"]:
        data = {key: item.get(key) for key in ("region", "zone", "cpu", "cpuUnit", "memoryGiB",
                "architecture", "gpu", "gpuCount", "computeUsdPerHour", "diskUsdPerMonth")}
        if item.get("instanceUsdPerHour") is not None:
            data.update(instanceUsdPerHour=item["instanceUsdPerHour"], priceIncludes=item.get("priceIncludes"))
        rows.append(row("gcp", item["id"], item["name"], **data, planId=item.get("scope")))
    result = {"rows": rows, "asOf": source["queriedAt"], "status": source["status"]}
    if isinstance(source.get("pricing"), dict):
        result["pricing"] = source["pricing"]
    return result


def oracle(source):
    rows = []
    volume = boot_pricing()
    listed = {(row["availabilityDomain"], row["shape"]) for row in source.get("shapes", [])}
    for key, plan in all_preset_details().items():
        if (plan["availabilityDomain"], plan["shape"]) not in listed:
            continue
        rows.append(row("oci", key, plan["label"], region=plan["region"], zone=plan["availabilityDomain"],
                        cpu=plan["ocpus"], cpuUnit="OCPU", baselineCpu=plan["baselineOcpus"],
                        memoryGB=plan["memoryGb"], architecture=plan["architecture"], gpuCount=0,
                        computeUsdPerHour=(plan["computePricing"] or {}).get("hour"),
                        diskUsdPerMonth=volume["month"], planId=key))
    for shape in source.get("shapes", []):
        zone, name = shape["availabilityDomain"], shape["shape"]
        cpu = shape.get("ocpuOptions") or {}
        ram = shape.get("memoryOptions") or {}
        rate = shape.get("computePricing") or {}
        # A flexible shape's default configuration and its minimum can differ.
        # Preserve unit prices separately and show a scalar cost only for a fixed configuration.
        rows.append(row("oci", f"{zone}/{name}", name, zone=zone, region=source["region"],
                        cpu=cpu.get("min") if cpu else shape.get("ocpus"), cpuMax=cpu.get("max"), cpuUnit="OCPU",
                        memoryGB=ram.get("minGb") if ram else shape.get("memoryGb"), memoryMaxGB=ram.get("maxGb"),
                        architecture=shape.get("architecture"), gpuCount=shape.get("gpus"),
                        computeUsdPerHour=None if shape.get("flexible") else rate.get("hour"),
                        usdPerOcpuHour=rate.get("perOcpuHour"), usdPerGBHour=rate.get("perGbHour")))
    return {"rows": rows, "asOf": source.get("queriedAt"), "status": source["status"]}


def colab():
    entries = []
    for key, (name, specs) in COLAB.items():
        kind = "CPU" if key == "cpu" else "TPU" if key.startswith("v") else "GPU"
        entries.append(row("colab", key, name, architecture=kind, gpu=name if kind == "GPU" else None,
                           accelerator=kind, specs=list(specs), planId=key))
    return {"rows": entries, "asOf": None, "status": "reference"}


def build(gcp_path, oci_source):
    return {"schemaVersion": 1, "generatedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "providers": {"gcp": google(gcp_path), "oci": oracle(oci_source), "colab": colab()}}


def main():
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gcp", type=Path, default=here / "gcp-catalog.json")
    parser.add_argument("--oci", type=Path, help="Saved OCI catalog JSON; otherwise use the registered reader")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.oci:
        source = json.loads(args.oci.read_text(encoding="utf-8-sig"))
    else:
        from oci_provision import catalog
        source = catalog(json.loads((here / "inventory.json").read_text(encoding="utf-8-sig")))
    data = build(args.gcp, source)
    if not data["providers"]["gcp"]["rows"] or not source.get("shapes"):
        raise SystemExit("Directory refresh incomplete; previous file retained.")
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=args.output.parent, delete=False, mode="w", encoding="utf-8") as stream:
            tmp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        os.replace(tmp, args.output)
    finally:
        if tmp and tmp.exists():
            tmp.unlink()
    print({p: len(d["rows"]) for p, d in data["providers"].items()})


if __name__ == "__main__":
    main()
