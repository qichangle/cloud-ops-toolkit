"""Export aggregate CC Switch session-ledger usage using a read-only SQLite snapshot."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, localcontext
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

from publish import HEADER, PRODUCTS, RANGE, USD, validate


HERE = Path(__file__).resolve().parent
DB = Path.home() / ".cc-switch" / "cc-switch.db"
HOSTS = HERE.parents[2] / "vps-ops" / "hosts.ssh"
A1 = "/usr/local/sbin/cloudops-cc-switch-usage-publish.py"
SSH = ["ssh.exe", "-F", str(HOSTS), "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "cloud-ops-origin"]
PRICE_FIELDS = """
    l.input_tokens, l.output_tokens, l.cache_read_tokens, l.cache_creation_tokens,
    l.input_token_semantics, l.input_cost_usd, l.output_cost_usd,
    l.cache_read_cost_usd, l.cache_creation_cost_usd, l.total_cost_usd,
    p.input_cost_per_million, p.output_cost_per_million,
    p.cache_read_cost_per_million, p.cache_creation_cost_per_million
"""


def utc(when):
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


def event_at(epoch):
    return utc(datetime.fromtimestamp(epoch, timezone.utc)) if epoch is not None else None


def decimal(text):
    return Decimal(text) if isinstance(text, str) and USD.fullmatch(text) else None


def row_value(app, fields):
    input_tokens, output, cache_read, cache_write, semantics = fields[:5]
    if any(type(n) is not int or n < 0 for n in fields[:4]) or semantics not in (0, 1, 2):
        return None
    components = tuple(map(decimal, fields[5:9]))
    recorded = decimal(fields[9])
    if recorded is None or None in components or sum(components) != recorded:
        return None
    if recorded > 0:
        # Preserve CC Switch's recorded per-component prices, including prior tier adjustments.
        return recorded

    # CC Switch stores all zero cost components for missing prices too.
    # Prove zero only where the exact effective model has rates for the observed token categories.
    if app in ("codex", "gemini"):
        if semantics == 0:
            input_tokens -= cache_read
        elif semantics == 1:
            input_tokens -= cache_read + cache_write
    tokens = (input_tokens, output, cache_read, cache_write)
    if input_tokens < 0 or not any(tokens):
        return None
    rates = tuple(map(decimal, fields[10:]))
    return recorded if all(not count or rate == 0 for count, rate in zip(tokens, rates)) else None


def product_row(conn, app, source, product, provider, start, end):
    query = f"""
        SELECT l.created_at, {PRICE_FIELDS}
          FROM proxy_request_logs l
          LEFT JOIN model_pricing p ON p.model_id = COALESCE(NULLIF(l.pricing_model, ''), l.model)
         WHERE l.app_type = ? AND l.data_source = ? AND l.status_code = 200
           AND l.created_at >= ? AND l.created_at < ? AND typeof(l.created_at) = 'integer'
    """
    count = unpriced = 0
    first = last = amount = None
    with localcontext() as context:
        context.prec = 48
        for date, *fields in conn.execute(query, (app, source, start, end)):
            count += 1
            first = min(date, first) if first is not None else date
            last = max(date, last) if last is not None else date
            value = row_value(app, fields)
            if value is None:
                unpriced += 1
            else:
                amount = value if amount is None else amount + value
    return {
        "id": product, "provider": provider, "product": product,
        "pricedUsd": format(amount, "f") if amount is not None else None,
        "successfulRequests": count, "unpricedCount": unpriced,
        "firstEventAt": event_at(first), "lastEventAt": event_at(last),
    }


def collect(db=DB, now=None):
    end = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    start = end - RANGE
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        latest = None
        products = []
        for (app, source), (product, provider) in PRODUCTS.items():
            args = (app, source, int(end.timestamp()))
            latest_row = conn.execute("""
                SELECT MAX(created_at) FROM proxy_request_logs
                 WHERE app_type=? AND data_source=? AND status_code=200
                   AND created_at > 0 AND created_at < ? AND typeof(created_at) = 'integer'
            """, args).fetchone()[0]
            if latest_row is not None:
                latest = max(latest_row, latest or 0)
            products.append(product_row(conn, app, source, product, provider, int(start.timestamp()), args[2]))
    data = {
        **HEADER, "collectedAt": utc(end), "lastEventAt": event_at(latest),
        "rangeStartAt": utc(start), "rangeEndAt": utc(end), "products": products,
    }
    validate(data)
    return data


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--publish", action="store_true", help="Publish only the aggregate projection to A1.")
    args = parser.parse_args()
    try:
        data = json.dumps(collect(), ensure_ascii=True, separators=(",", ":")).encode("ascii")
        if args.publish:
            result = subprocess.run(
                [*SSH, "sudo", "-n", "/usr/bin/python3", "-B", A1], input=data,
                capture_output=True, timeout=40, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if result.returncode or result.stdout.strip() != b"ok":
                raise RuntimeError
    except (OSError, OverflowError, sqlite3.Error, ValueError, RuntimeError, subprocess.SubprocessError):
        if sys.stderr is not None:
            print("CC Switch projection failed. The last accepted sample retains its original timestamps.",
                  file=sys.stderr)
        return 1
    if sys.stdout is not None:
        print("ok" if args.publish else data.decode("ascii"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
