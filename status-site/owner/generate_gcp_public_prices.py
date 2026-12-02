"""Compile saved Google Compute Engine price pages and an observed machine catalog.

Download the URLs printed by --sources as HTML named <source>.html. Supply the
UTC times the pages were retrieved and the catalog's fields/rows projection.
This tool uses local inputs only and writes a candidate JSON file before replacement.
"""

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
from html import unescape
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile


SOURCES = (
    "general-purpose", "compute-optimized", "memory-optimized",
    "network-optimized", "accelerator-optimized",
)
PRICE_URL = "https://cloud.google.com/products/compute/pricing/{}?hl=en"
HARDWARE_URL = "https://docs.cloud.google.com/compute/docs/reference/rest/v1/machineTypes/list"
PAGE_DATA = re.compile(r"AF_initDataCallback\(\{key: 'ds:0', hash: '\d+', data:")
REGION = re.compile(r".+ \(([a-z]+(?:-[a-z]+)+[0-9]+)\)")
RATE = re.compile(r"\$([0-9]+(?:\.[0-9]+)?)\s*/\s*1 hour")
MEMORY = re.compile(r"([\d,]+(?:\.\d+)?)\s*(?:GiB)?")
PRICE_COLUMNS = {"price(usd)", "default(usd)"}
CPU_COLUMNS = {"virtual cpus", "vcpu", "vcpus", "cores", "cores (hyper threaded)"}
ARM_SERIES = {"c4a", "n4a", "t2a"}
N1_SKYLAKE = {"n1-standard-96", "n1-highmem-96", "n1-highcpu-96"}
GPU_KINDS = (
    ("g2-standard-", "nvidia l4", "nvidia-l4"),
    ("g4-standard-", "nvidia rtx pro 6000", "nvidia-rtx-pro-6000"),
    ("a2-highgpu-", "nvidia a100", "nvidia-tesla-a100"),
    ("a2-megagpu-", "nvidia a100", "nvidia-tesla-a100"),
    ("a2-ultragpu-", "nvidia a100", "nvidia-a100-80gb"),
    ("a3-megagpu-", "nvidia h100", "nvidia-h100-mega-80gb"),
    ("a3-ultragpu-", "nvidia h200", "nvidia-h200-141gb"),
    ("a4-highgpu-", "nvidia b200", "nvidia-b200"),
)
GPU_COMPONENTS = re.compile(
    r"GPUs:\s*(\d+(?:/\d+)?) vCPUs:\s*(\d+) Memory:\s*([\d,]+)\s*(?:GiB|GB)"
    r"(?: SSD:\s*([\d,]+)\s*GiB)?"
)


def cell_text(cell):
    # Google encodes cells without content as [] at the text position.
    markup = cell[3][1][1] if cell[3] else ""
    without_notes = re.sub(r"<sup\b[^>]*>.*?</sup>", "", markup)
    return " ".join(unescape(re.sub(r"<[^>]+>", " ", without_notes)).split())


def regional_tables(node):
    if isinstance(node, dict):
        yield from regional_tables(list(node.values()))
    if not isinstance(node, list):
        return
    # Only take tables actually selectable in the enclosing region dropdown.
    if (len(node) >= 4 and node[0] in ([1, 2, 3], [1, 2], [2, 3])
            and isinstance(node[1], list) and isinstance(node[3], list)):
        options = {label for label in node[1] if isinstance(label, str) and REGION.fullmatch(label)}
        if options:
            for table in node[3]:
                if len(table) < 4 or not isinstance(table[2], str) or table[2] not in options:
                    continue
                # The page's hourly toggle. Also verify the price unit per cell.
                if table[3] == [3] and isinstance(table[0], list) and isinstance(table[1], list):
                    yield REGION.fullmatch(table[2])[1], table[0], table[1]
            return
    for child in node:
        yield from regional_tables(child)


def page_rows(raw):
    page = raw.decode("utf-8")
    match = PAGE_DATA.search(page)
    if not match:
        raise ValueError("Missing official price table data")
    data, _ = json.JSONDecoder().raw_decode(page, match.end())
    for region, headers, rows in regional_tables(data):
        # Multiple headings and merged cells occur outside the machine tables.
        if len(headers) != 1 or len(headers[0]) != 1:
            continue
        columns = [cell_text(cell).lower() for cell in headers[0][0]]
        if not columns or columns[0] not in ("machine type", "vm shape"):
            continue
        price_columns = [i for i, label in enumerate(columns)
                         if re.sub(r"[ *]", "", label) in PRICE_COLUMNS]
        if len(price_columns) != 1:
            continue
        for row in rows:
            if len(row) != 1 or len(row[0]) != len(columns):
                continue
            cells = [cell_text(cell) for cell in row[0]]
            rate = RATE.fullmatch(cells[price_columns[0]])
            if rate and Decimal(rate[1]) > 0:
                name = cells[0]
                machine, _, qualifier = name.partition(" ")
                # The official N1 table appends this platform note to these SKUs.
                if machine in N1_SKYLAKE and qualifier == "Skylake Platform only":
                    name = machine
                yield region, name, dict(zip(columns, cells)), rate[1]


def catalog_shapes(catalog):
    fields = catalog["fields"]
    shapes = defaultdict(set)
    for values in catalog["rows"]:
        row = dict(zip(fields, values))
        shapes[row["name"]].add((row["architecture"], row["cpu"], int(row["memoryGiB"] * 1024),
                                 row["gpu"], row["gpuCount"]))
    return shapes


def machine_key(name, cells, shapes):
    cpu = next((cells[label] for label in cells if label in CPU_COLUMNS), "")
    memory = MEMORY.fullmatch(cells.get("memory", ""))
    if (not cpu.isdecimal() or not memory or "-lssd" in name or "lssd" in name.split("-")[-1]
            or cells.get("local ssd", "-") not in ("-", "\u2014", "0", "0 GiB")):
        return None
    # The public page rounds legacy fractional RAM values. Use exact API memory
    # only if it is within 1 MiB of the displayed figure. Integral values must agree.
    ram_mib = Decimal(memory[1].replace(",", "")) * 1024
    arch = "ARM64" if name.split("-", 1)[0] in ARM_SERIES else "X86_64"
    matched = {
        shape[:3] for shape in shapes.get(name, ())
        if shape[:2] == (arch, int(cpu)) and shape[3:] == (None, 0)
        and abs(shape[2] - ram_mib) < 1
    }
    return next(iter(matched)) if len(matched) == 1 else None


def instance_key(name, cells, shapes):
    gpu = next((kind for prefix, label, kind in GPU_KINDS
                if name.startswith(prefix) and cells.get("gpu", "").lower() == label), None)
    components = GPU_COMPONENTS.fullmatch(cells.get("components", ""))
    if not gpu or not components:
        return None
    count = Fraction(components[1])
    units = int(count) if count.denominator == 1 else float(count)
    local_ssd = bool(components[4] and int(components[4].replace(",", "")))
    hardware = ("X86_64", int(components[2]), int(components[3].replace(",", "")) * 1024, gpu)
    if any(shape[:4] == hardware and shape[4] in (units, max(1, units))
           for shape in shapes.get(name, ())):
        return (*hardware, units, local_ssd)
    return None


def merge_quote(entries, name, key, region, rate):
    entry = entries.setdefault(name, [*key, {}])
    if entry[:-1] != list(key):
        raise ValueError(f"Conflicting machine dimensions for {name}")
    old_rate = entry[-1].setdefault(region, rate)
    if Decimal(old_rate) != Decimal(rate):
        raise ValueError(f"Conflicting default USD rates for {region}/{name}: {old_rate} != {rate}")


def coverage(book, catalog):
    cpu = Counter(region for row in book["machines"].values() for region in row[-1])
    gpu = Counter(region for row in book["instances"].values() for region in row[-1])
    rows = Counter()
    quoted = Counter()
    names = defaultdict(set)
    quoted_names = defaultdict(set)
    for values in catalog["rows"]:
        row = dict(zip(catalog["fields"], values))
        region, name = row["region"], row["name"]
        rows[region] += 1
        names[region].add(name)
        hardware = [row["architecture"], row["cpu"], int(row["memoryGiB"] * 1024)]
        if row["gpu"]:
            entry = book["instances"].get(name)
            matches = (entry and entry[:4] == [*hardware, row["gpu"]]
                       and row["gpuCount"] in (entry[4], max(1, entry[4])))
        else:
            entry = book["machines"].get(name)
            matches = entry and entry[:3] == hardware
        if matches and region in entry[-1]:
            quoted[region] += 1
            quoted_names[region].add(name)
    return {
        region: {"machines": cpu[region], "instances": gpu[region], "catalogRows": rows[region],
                 "quotedCatalogRows": quoted[region], "catalogMachines": len(names[region]),
                 "quotedCatalogMachines": len(quoted_names[region])}
        for region in sorted(cpu.keys() | gpu.keys() | rows.keys())
    }


def compile_book(pages, catalog, checked_at, instance_checked_at):
    shapes = catalog_shapes(catalog)
    book = {"checkedAt": checked_at, "instanceCheckedAt": instance_checked_at, "sources": {},
            "hardwareSource": HARDWARE_URL, "machines": {}, "instances": {}}
    for source in SOURCES:
        raw = pages[source]
        accelerator = source == "accelerator-optimized"
        book["sources"][source] = {"url": PRICE_URL.format(source), "sha256": sha256(raw).hexdigest(),
                                   "checkedAt": instance_checked_at if accelerator else checked_at}
        entries = book["instances" if accelerator else "machines"]
        previous_count = sum(len(row[-1]) for row in entries.values())
        for region, name, cells, rate in page_rows(raw):
            if accelerator:
                key = instance_key(name, cells, shapes)
            else:
                hardware = machine_key(name, cells, shapes)
                key = (*hardware, source) if hardware else None
            if key:
                merge_quote(entries, name, key, region, rate)
        if sum(len(row[-1]) for row in entries.values()) == previous_count:
            raise ValueError(f"No verified quotes extracted from {source}")
    book["coverageByRegion"] = coverage(book, catalog)
    return book


def baseline_gaps(book, baseline):
    for section in ("machines", "instances"):
        for name, old in baseline[section].items():
            new = book[section].get(name, [])
            for region, rate in old[-1].items():
                observed = new[-1].get(region) if new[:-1] == old[:-1] else None
                if observed is None or Decimal(observed) != Decimal(rate):
                    yield section, name, region, rate, observed


def serialize(book):
    # One line per machine keeps review and version comparisons practical.
    dictionaries = {"machines", "instances", "coverageByRegion"}
    lines = []
    for field, value in book.items():
        if field in dictionaries:
            rows = ",\n".join(f"    {json.dumps(key)}: {json.dumps(row, sort_keys=True)}"
                              for key, row in sorted(value.items()))
            lines.append(f"  {json.dumps(field)}: {{\n{rows}\n  }}")
        else:
            lines.append(f"  {json.dumps(field)}: {json.dumps(value)}")
    return "{\n" + ",\n".join(lines) + "\n}\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", action="store_true")
    parser.add_argument("--html-dir", type=Path)
    parser.add_argument("--catalog", type=Path)
    parser.add_argument("--checked-at", type=datetime.fromisoformat)
    parser.add_argument("--instance-checked-at", type=datetime.fromisoformat)
    parser.add_argument("--baseline", type=Path)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.sources:
        for name in SOURCES:
            print(f"{name}.html {PRICE_URL.format(name)}")
        return
    if not all((args.html_dir, args.catalog, args.checked_at, args.instance_checked_at,
                args.baseline, args.output)):
        parser.error("HTML directory, catalog, both check timestamps, baseline and output are required")
    if any(x.utcoffset() != timezone.utc.utcoffset(None)
           for x in (args.checked_at, args.instance_checked_at)):
        parser.error("Check timestamps need an explicit UTC offset")
    pages = {name: (args.html_dir / f"{name}.html").read_bytes() for name in SOURCES}
    catalog_data = args.catalog.read_bytes()
    book = compile_book(pages, json.loads(catalog_data), args.checked_at.isoformat(),
                        args.instance_checked_at.isoformat())
    book["hardwareSha256"] = sha256(catalog_data).hexdigest()
    old_book = json.loads(args.baseline.read_bytes())
    gaps = list(baseline_gaps(book, old_book))
    if gaps:
        for gap in gaps:
            print(*gap)
        parser.exit(1, f"{len(gaps)} baseline rate differences; no output written\n")
    with NamedTemporaryFile("wb", dir=args.output.parent, delete=False) as handle:
        handle.write(serialize(book).encode("utf-8"))
        staged = Path(handle.name)
    try:
        staged.replace(args.output)
    finally:
        if staged.exists():
            staged.unlink()


if __name__ == "__main__":
    main()
