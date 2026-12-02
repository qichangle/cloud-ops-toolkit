"""Tenant-wide OCI Cost Analysis observations shared by Windows and Phoenix."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal, localcontext
import math
import re
from time import monotonic


STATUSES = frozenset({
    "ok", "permission_denied", "auth_unavailable", "query_failed", "timeout",
    "empty_report", "mixed_currency", "invalid_report",
})


def window(now):
    today = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return today.replace(day=1), today + timedelta(days=1)


def query_status(error):
    if error.status == 403 or error.code == "NotAuthorizedOrNotFound":
        return "permission_denied"
    if error.status == 401:
        return "auth_unavailable"
    return "query_failed"


def request_for(model, tenancy, start, end):
    return model(tenant_id=tenancy, time_usage_started=start, time_usage_ended=end,
                 granularity="DAILY", query_type="COST", group_by=["currency"], is_aggregate_by_time=False)


def currency_code(value):
    return isinstance(value, str) and bool(re.fullmatch(r"[A-Z]{3}", value))


def finite_amount(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def report(client, request, start, end):
    currencies, amounts, seen = set(), [], set()
    deadline = monotonic() + 25
    page = None
    while True:
        if monotonic() >= deadline:
            return "timeout", None
        response = client.request_summarized_usages(request, page=page)
        if response.status != 200 or response.data.items is None:
            return "invalid_report", None
        for item in response.data.items:
            if item.is_forecast:
                continue
            lower, upper = item.time_usage_started, item.time_usage_ended
            if any(not isinstance(value, datetime) or value.utcoffset() is None for value in (lower, upper)):
                return "invalid_report", None
            if lower >= upper:
                return "invalid_report", None
            if upper <= start or lower >= end:
                continue
            if not start <= lower < upper <= end:
                return "invalid_report", None
            amount, currency = item.computed_amount, item.currency
            if not currency_code(currency) or not finite_amount(amount):
                return "invalid_report", None
            currencies.add(currency)
            # Preserve decimal cancellation (for example 0.1 + 0.2 - 0.3).
            amounts.append(Decimal(str(amount)))
        page = response.next_page
        if not page:
            break
        if page in seen or len(seen) >= 63:
            return "invalid_report", None
        seen.add(page)
    if not currencies:
        return "empty_report", None
    if len(currencies) != 1:
        return "mixed_currency", None
    # Allow enough precision for the full exponent range and a carry from every row.
    with localcontext() as context:
        context.prec = (max(amount.adjusted() for amount in amounts)
                        - min(amount.as_tuple().exponent for amount in amounts)
                        + len(str(len(amounts))) + 1)
        total = float(sum(amounts))
    if not finite_amount(total):
        return "invalid_report", None
    return "ok", {"amount": total, "currency": currencies.pop(), "start": start.isoformat(),
                  "end": end.isoformat(), "endExclusive": True}


def utc(value):
    try:
        stamp = datetime.fromisoformat(value)
        return stamp if stamp.utcoffset() == timedelta(0) else None
    except (TypeError, ValueError):
        return None


def valid_cost(cost):
    if not isinstance(cost, dict) or not finite_amount(cost.get("amount")) or not currency_code(cost.get("currency")):
        return False
    observed = utc(cost.get("asOf"))
    start, end = utc(cost.get("start")), utc(cost.get("end"))
    if observed is None or start is None or end is None:
        return False
    try:
        month_end = (start + timedelta(days=32)).replace(day=1)
        # Legacy collectors stamped at publication, which can cross UTC midnight.
        return (cost.get("endExclusive") is True and start == window(start)[0]
                and start <= observed < end + timedelta(minutes=3)
                and start < end <= min(window(observed)[1], month_end)
                and not (end.hour or end.minute or end.second or end.microsecond))
    except OverflowError:
        return False


def windows_observation(status, cost, observed):
    if status not in STATUSES:
        status = "query_failed"
    return {
        "monthCost": ({**cost, "asOf": observed.isoformat(), "source": "windows-usage-api"}
                      if status == "ok" and cost else None),
        "monthCostStatus": status,
        "monthCostCheckedAt": observed.isoformat(),
    }


def windows_fields(cloud, snapshot_time):
    stamp = cloud.get("monthCostCheckedAt")
    status = cloud.get("monthCostStatus")
    cost = cloud.get("monthCost")
    if status is None and isinstance(cost, dict) and utc(snapshot_time):
        # Legacy Windows used publication time as its only timestamp.
        cost = {**cost, "asOf": snapshot_time, "endExclusive": True, "source": "windows-usage-api",
                "legacyTimestamp": True}
        status, stamp = "ok" if valid_cost(cost) else "invalid_report", snapshot_time
    check, published = utc(stamp), utc(snapshot_time)
    if not check or published and check > published:
        return {}
    if not isinstance(status, str) or status not in STATUSES:
        status = "query_failed"
    if not valid_cost(cost) or utc(cost["asOf"]) > check:
        cost = None
        if status == "ok":
            status = "invalid_report"
    elif cost is not None:
        legacy_timestamp = cost.get("legacyTimestamp") is True
        cost = {key: cost[key] for key in ("amount", "currency", "start", "end", "endExclusive", "asOf")}
        cost["source"] = "windows-usage-api"
        if legacy_timestamp:
            cost["legacyTimestamp"] = True
    return {"monthCost": cost, "monthCostStatus": status, "monthCostCheckedAt": stamp}


def merge_windows_cost(previous, incoming, previous_time, incoming_time):
    """Order attempts separately from the last successful official value."""
    earlier = windows_fields(previous, previous_time)
    later = windows_fields(incoming, incoming_time)
    if not later and (incoming_at := utc(incoming_time)):
        later = windows_observation("query_failed", None, incoming_at)
    if not earlier or not later:
        return later or earlier
    if utc(earlier["monthCostCheckedAt"]) > utc(later["monthCostCheckedAt"]):
        earlier, later = later, earlier
    saved, current = earlier["monthCost"], later["monthCost"]
    if saved and (not current or utc(saved["asOf"]) > utc(current["asOf"])):
        return {**later, "monthCost": saved}
    return later
