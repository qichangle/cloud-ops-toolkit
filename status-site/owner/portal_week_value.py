"""Price observations within an explicitly identified usage range and quota pool."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import re

import ai_usage_portal as ai
import portal
import portal_t3 as t3


COVERAGES = {"all_clients", "t3_only", "local_bound", "unknown"}
USD_PATTERN = re.compile(r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,12})?")
REASONS = {
    "observed": "已有同一额度池的可计价观测与用量配对。",
    "recent_range": "最近七天仅为消费观察区间，和订阅周窗口分别统计。",
    "no_priced_cost": "当前范围内没有可核对的计价消费。",
    "pricing_missing": "缺少同范围的费率依据或未计价条目覆盖。",
    "window_missing": "缺少厂商明确周窗口起止或来源。",
    "coverage_unknown": "这段消费的设备覆盖范围尚未核对。",
    "account_pool_unmapped": "本机 T3 计价记录缺少与此订阅账号和配额池的绑定。",
    "usage_missing": "没有足够的同额度池用量观测。",
    "reset_boundary": "额度或消费计数发生变化，需从新段重新配对。",
    "usage_unchanged": "可比观测间没有可用于折算的占用增量。",
    "cost_unchanged": "配对观测间没有可用于折算的正向计价增量。",
    "local_estimate": "用该账户本地可计价记录折算，假设覆盖区间的请求和额度消耗关系延续。",
}


def time_text(value):
    return value.isoformat() if value else ""


def priced_amount(value):
    if type(value) in (int, float):
        try:
            with localcontext() as math:
                math.prec = 36
                number = Decimal(str(value))
                if not number.is_finite() or not 0 <= number < 10**16:
                    return None
                value = format(round(number, 12).normalize(), "f")
        except InvalidOperation:
            return None
    return Decimal(value) if isinstance(value, str) and USD_PATTERN.fullmatch(value) else None


def count_value(value):
    return value if type(value) is int and 0 <= value < 2**53 else None


def model_breakdown(raw):
    if not isinstance(raw, list):
        return []
    result = []
    for item in raw[:32]:
        item = portal.object_or_empty(item)
        name = t3.label(item.get("model"))
        if not re.fullmatch(r"(?:gpt|claude|codex|o[134])[a-z0-9_.-]{0,79}", name):
            continue
        amount = priced_amount(item.get("valuedUsd"))
        result.append({"model": name, "requests": count_value(item.get("requests")),
                       "unpricedCount": count_value(item.get("unpricedCount")),
                       "valuedUsd": format(amount, "f") if amount is not None else None})
    return result


def value_row(raw, now):
    source = portal.object_or_empty(raw)
    provider, product, kind = (source.get(field) for field in ("provider", "product", "rangeKind"))
    if kind not in ("provider_week", "recent_7d") or not isinstance(product, str) or not isinstance(provider, str):
        return None
    if t3.PRODUCTS.get(product, (None,))[0] != provider:
        if (kind, provider, product) != ("recent_7d", "unattributed", "t3_code"):
            return None
    identifier, pool = source.get("id"), source.get("poolId")
    if any(not isinstance(key, str) or not t3.KEY.fullmatch(key) or portal.SECRET.search(key)
           for key in (identifier, pool)):
        return None
    coverage = t3.label(source.get("coverage"))
    if coverage not in COVERAGES:
        coverage = "unknown"
    start, end, valued_from = (ai.instant(source.get(key)) for key in ("windowStartAt", "windowEndAt", "valuedFromAt"))
    if valued_from is None or (start and valued_from < start) or (end and valued_from >= end):
        return None
    alias = t3.label(source.get("accountAlias"))
    if kind == "provider_week" and not alias:
        return None
    if kind == "provider_week" and (start is None or end is None):
        # This series may still supply a priced interval, without a verified provider window.
        start, end = None, None
    date = source.get("pricingAsOf")
    price_as_of = date if isinstance(date, str) and portal.valid_date(date) else time_text(ai.instant(date))
    price_source = t3.label(source.get("pricingSource"))
    closed = ai.instant(source.get("closedAt"))
    if not (start and end and closed and start < closed < end):
        closed = None
    linked_pool = t3.label(source.get("linkedPoolId"), limit=64)
    price_labels = {
        "t3_api_equivalent_rates": "T3 Code · API 等值费率",
        "t3_table_window_rates": "T3 费率表 · 按记录档位和缓存计价",
        "t3_rates_cc_verified": "T3 费率表及 CC Switch 已留痕费率",
    }
    result = {
        "id": identifier, "provider": provider, "product": product, "accountAlias": alias,
        "poolId": pool, "rangeKind": kind, "windowStartAt": time_text(start), "windowEndAt": time_text(end),
        "valuedFromAt": time_text(valued_from), "valuedThroughAt": "", "valuedUsd": "",
        "usedPercent": "", "usedObservedAt": "",
        "unpricedCount": None, "coverage": coverage, "windowSource": t3.label(source.get("windowSource")),
        "pricingSource": price_labels.get(price_source, price_source),
        "pricingAsOf": price_as_of,
        "estimateUsd": "", "remainingEstimateUsd": "", "estimateMethod": "",
        "estimateFromAt": "", "estimateThroughAt": "", "estimateDeltaUsd": "", "estimateDeltaPercent": "",
        "active": bool(start and end and start <= now < (closed or end)),
        "closedAt": time_text(closed),
        "linkedPoolId": linked_pool if t3.KEY.fullmatch(linked_pool) else "",
        "coverageLabel": t3.label(source.get("coverageLabel")),
        "attributionBasis": t3.label(source.get("attributionBasis")),
        "coveredRequests": count_value(source.get("coveredRequests")),
        "unassignedRequests": count_value(source.get("unassignedRequests")),
        "ccMatchedRequests": count_value(source.get("ccMatchedRequests")),
        "modelBreakdown": model_breakdown(source.get("modelBreakdown")),
        "estimateLowerUsd": "", "estimateUpperUsd": "",
    }
    samples = observations(source.get("observations"), valued_from, closed or end, now,
                           include_endpoint=kind == "recent_7d")
    result["points"] = [
        {"at": time_text(item["at"]),
         "usedPercent": format(item["used"], "f") if item["used"] is not None else None,
         "valuedUsd": format(item["cost"], "f") if item["cost"] is not None else None,
         "unpricedCount": item["unpriced"], "breakBefore": item["break"]}
        for item in samples
    ]
    last_usage = next((item for item in reversed(samples) if item["used"] is not None), None)
    if last_usage is not None:
        result.update(usedObservedAt=time_text(last_usage["at"]), usedPercent=format(last_usage["used"], "f"))
    last_cost = next((item for item in reversed(samples) if item["cost"] is not None), None)
    if last_cost is not None and result["pricingSource"]:
        result.update(valuedThroughAt=time_text(last_cost["at"]), valuedUsd=format(last_cost["cost"], "f"),
                      unpricedCount=last_cost["unpriced"])
    if last_cost is None and source.get("evidenceGap") == "usage_records_not_bound_to_account_and_pool":
        reason = "account_pool_unmapped"
    elif coverage == "local_bound":
        reason = local_estimate(result, samples, start)
    else:
        reason = estimate(result, samples, last_cost, start, end, valued_from)
    return {**result, "reasonCode": reason, "reason": REASONS[reason]}


def observations(raw, valued_from, end, now, *, include_endpoint=False):
    if not isinstance(raw, list):
        return []
    by_time, ids, conflicts = {}, {}, set()
    for value in raw[:512]:
        value = portal.object_or_empty(value)
        identifier, timestamp = value.get("id"), ai.instant(value.get("at"))
        if (not isinstance(identifier, str) or not t3.KEY.fullmatch(identifier)
                or timestamp is None or not valued_from <= timestamp <= now
                or (end is not None and (timestamp > end or timestamp == end and not include_endpoint))):
            continue
        priced, percent = priced_amount(value.get("valuedUsd")), t3.amount(value.get("usedPercent"))
        count = value.get("unpricedCount")
        epoch = t3.label(value.get("resetEpoch"), limit=64)
        sample = {
            "at": timestamp, "cost": priced,
            "used": Decimal(percent) if percent and Decimal(percent) <= 100 else None,
            "unpriced": count_value(count),
            "epoch": epoch, "break": value.get("breakBefore") is True,
        }
        prior = ids.get(identifier)
        if prior is not None and prior != sample:
            conflicts.update((prior["at"], timestamp))
            continue
        ids[identifier] = sample
        if timestamp in by_time and by_time[timestamp] != sample:
            conflicts.add(timestamp)
        else:
            by_time[timestamp] = sample
    return [dict(by_time[at], cost=None, used=None, unpriced=None, **{"break": True}) if at in conflicts else by_time[at]
            for at in sorted(by_time)]


def comparable(sample):
    return sample is not None and all(sample[key] is not None for key in ("cost", "used", "unpriced"))


def segment(samples, through):
    base = previous = None
    full_continuity = True
    reason = "usage_missing"
    for sample in samples:
        if sample["at"] > through:
            break
        if not comparable(sample):
            previous = base = None
            full_continuity = False
            reason = "reset_boundary" if sample["break"] else "usage_missing"
            continue
        if sample["break"] or (previous is not None and (
            sample["epoch"] != previous["epoch"] or sample["used"] < previous["used"] or
            sample["cost"] < previous["cost"] or sample["unpriced"] < previous["unpriced"]
        )):
            base = sample
            full_continuity = False
            reason = "reset_boundary"
        elif previous is not None and sample["unpriced"] > previous["unpriced"]:
            base = sample
            full_continuity = False
            reason = "pricing_missing"
        elif base is None:
            base = sample
        previous = sample
    return base, full_continuity, reason


def estimate(row, samples, last, start, end, valued_from):
    if last is None:
        return "no_priced_cost"
    if row["rangeKind"] == "recent_7d":
        return "recent_range"
    if not start or not end or not row["windowSource"]:
        return "window_missing"
    if not row["pricingSource"] or last["unpriced"] is None:
        return "pricing_missing"
    if row["coverage"] == "unknown":
        return "coverage_unknown"
    if not comparable(last):
        return "usage_missing"
    newest = samples[-1]
    if newest["at"] > last["at"]:
        if (newest["break"] or newest["epoch"] != last["epoch"]
                or (newest["used"] is not None and newest["used"] < last["used"])):
            return "reset_boundary"
        return "usage_missing"
    base, continuous, reason = segment(samples, last["at"])
    if row["coverage"] == "all_clients" and valued_from == start and continuous and last["unpriced"] == 0:
        return project(row, "full_window", start, last, last["cost"], last["used"])
    if base is None or base["at"] == last["at"]:
        return reason
    return project(row, "paired_delta", base["at"], last, last["cost"] - base["cost"], last["used"] - base["used"])


def local_estimate(row, samples, start):
    if not row["valuedUsd"]:
        return "no_priced_cost"
    # Cost-only observations can follow the last percentage reading. Preserve
    # them in the amount and plot while using only actual paired observations.
    paired = [item for item in samples if item["used"] is not None or item["break"]]
    last = next((item for item in reversed(paired) if comparable(item)), None)
    if last is None:
        return "usage_missing"
    later = [item for item in paired if item["at"] > last["at"]]
    if any(item["break"] or item["epoch"] != last["epoch"]
           or (item["used"] is not None and item["used"] < last["used"]) for item in later):
        return "reset_boundary"
    base, continuous, _ = segment(paired, last["at"])
    if base and base["at"] < last["at"] and last["used"] - base["used"] > 1 and last["cost"] > base["cost"]:
        since, cost, percent = base["at"], last["cost"] - base["cost"], last["used"] - base["used"]
        method = "paired_delta"
    elif continuous and start and last["used"] > 1 and last["cost"] > 0:
        since, cost, percent = start, last["cost"], last["used"]
        method = "local_window_ratio"
    else:
        return "usage_unchanged" if last["used"] <= 1 else "usage_missing"
    reason = project(row, method, since, last, cost, percent)
    if reason == "observed":
        # Allow one percentage point per endpoint for quantization.
        error = Decimal(2 if method == "paired_delta" else 1)
        row["estimateLowerUsd"] = format(cost * 100 / min(Decimal(100), percent + error), ".2f")
        if percent > error:
            row["estimateUpperUsd"] = format(cost * 100 / (percent - error), ".2f")
        return "local_estimate"
    return reason


def project(row, method, since, sample, delta_usd, delta_percent):
    if delta_percent <= 0:
        return "usage_unchanged"
    if delta_usd <= 0:
        return "cost_unchanged"
    with localcontext() as math:
        math.prec = 45
        estimate_usd = delta_usd * 100 / delta_percent
        remaining = estimate_usd * (100 - sample["used"]) / 100
        row.update(
            estimateUsd=format(estimate_usd, ".2f"),
            remainingEstimateUsd=format(remaining, ".2f") if row["active"] else "",
            estimateMethod=method, estimateFromAt=time_text(since), estimateThroughAt=time_text(sample["at"]),
            estimateDeltaUsd=format(delta_usd, "f"), estimateDeltaPercent=format(delta_percent, "f"),
        )
    return "observed"


def values(snapshot, now=None):
    if type(snapshot.get("schemaVersion")) is not int or snapshot["schemaVersion"] != 1:
        return []
    entries = snapshot.get("valueSeries")
    if not isinstance(entries, list):
        return []
    now = now or datetime.now(timezone.utc)
    unique = {}
    for value in entries[:40]:
        row = value_row(value, now)
        if row is None:
            continue
        identity = tuple(row[key] for key in ("provider", "product", "accountAlias", "poolId", "rangeKind",
                                             "windowStartAt", "windowEndAt"))
        if not row["windowStartAt"]:
            identity += (row["valuedFromAt"],)
        prior = unique.get(identity)
        if prior is None or value_time(row) > value_time(prior):
            unique[identity] = row
    return sorted(unique.values(), key=lambda row: (row["active"], value_time(row)), reverse=True)


def value_time(row):
    observed = ai.instant(row["valuedThroughAt"])
    return observed if observed else datetime.min.replace(tzinfo=timezone.utc)
