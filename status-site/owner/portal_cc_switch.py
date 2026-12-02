"""Read the CC Switch ledger without merging it with any other observation source."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import ai_usage_portal as ai
import portal
import portal_t3 as t3
from portal_week_value import priced_amount, time_text


SNAPSHOT = Path("/var/lib/cloudops-cc-switch/current.json")
PRODUCTS = {"codex", "claude_code", "gemini_cli", "antigravity"}
NOTES = (
    "仅覆盖本机 CC Switch 记录的成功请求。",
    "来源可能与 T3 记录重叠，两者金额不可相加。",
    "金额按 CC Switch 账本的 API 等价口径，账号和订阅额度池未绑定。",
)


def count(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def product_row(raw, start, end):
    raw = portal.object_or_empty(raw)
    product = raw.get("product")
    if not isinstance(product, str) or product not in PRODUCTS or raw.get("id") != product:
        return None
    provider, title = t3.PRODUCTS[product]
    requests, unpriced = count(raw.get("successfulRequests")), count(raw.get("unpricedCount"))
    if raw.get("provider") != provider or requests is None or unpriced is None or unpriced > requests:
        return None
    first, last = (ai.instant(raw.get(key)) for key in ("firstEventAt", "lastEventAt"))
    if requests and (first is None or last is None or not start <= first <= last < end):
        return None
    priced = priced_amount(raw.get("pricedUsd")) if requests > unpriced else None
    return {"id": product, "provider": provider, "product": product, "title": title,
            "successfulRequests": requests, "unpricedCount": unpriced,
            "pricedUsd": format(priced, "f") if priced is not None else "",
            "firstEventAt": time_text(first), "lastEventAt": time_text(last)}


def read(path=None, now=None):
    now = now or datetime.now(timezone.utc)
    source = portal.read_snapshot(SNAPSHOT if path is None else path, limit=128 * 1024)
    result = {
        "source": "cc_switch", "status": "unavailable", "coverage": "local_cc_switch_ledger",
        "rangeKind": "rolling_168h", "collectedAt": "", "lastEventAt": "", "rangeStartAt": "",
        "rangeEndAt": "", "pricingSource": "", "pricingAsOf": "", "products": [], "notes": list(NOTES),
    }
    if (type(source.get("schemaVersion")) is not int or source["schemaVersion"] != 1
            or source.get("source") != "cc_switch" or source.get("coverage") != "local_cc_switch_ledger"):
        return result
    collected, start, end, latest = (ai.instant(source.get(key)) for key in
                                    ("collectedAt", "rangeStartAt", "rangeEndAt", "lastEventAt"))
    if (not collected or not start or not end or end - start != timedelta(hours=168)
            or end > collected or now + timedelta(seconds=90) < collected):
        return result
    rows = source.get("products")
    pricing = source.get("pricingSource") == "cc_switch_recorded_api_equivalent"
    by_product = {}
    if isinstance(rows, list):
        for raw in rows[:12]:
            row = product_row(raw, start, end)
            if row and row["id"] not in by_product:
                if not pricing:
                    row["pricedUsd"] = ""
                by_product[row["id"]] = row
    pricing_date = source.get("pricingAsOf")
    result.update(
        status="stale" if now - collected > timedelta(minutes=15) else "available",
        collectedAt=time_text(collected), lastEventAt=time_text(latest) if latest and latest <= collected else "",
        rangeStartAt=time_text(start), rangeEndAt=time_text(end),
        pricingSource="CC Switch · 账本记录的 API 等价值" if pricing else "",
        pricingAsOf=pricing_date if isinstance(pricing_date, str) and portal.valid_date(pricing_date) else "",
        products=list(by_product.values()),
    )
    return result
