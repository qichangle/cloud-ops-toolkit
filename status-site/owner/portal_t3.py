"""Read the private, sanitized T3 quota projection."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import re

import ai_usage_portal as ai
import portal


SNAPSHOT = Path("/var/lib/cloudops-t3-usage/current.json")
PRODUCTS = {
    "codex": ("gpt", "Codex"), "chatgpt_web": ("gpt", "ChatGPT 网页"),
    "claude_code": ("claude", "Claude Code"), "claude_web": ("claude", "Claude 网页"),
    "gemini_cli": ("gemini", "Gemini CLI"), "gemini_web": ("gemini", "Gemini 网页"),
    "antigravity": ("gemini", "Antigravity"),
}
KEY = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
PRIVATE_TEXT = re.compile(r"https?://|[^\s@]+@[^\s@]+\.[^\s@]+", re.I)


def label(value, limit=80):
    if (isinstance(value, str) and len(value) <= limit and value.isprintable()
            and not portal.SECRET.search(value) and not PRIVATE_TEXT.search(value)):
        return value.strip()
    return ""


def amount(value):
    if type(value) in (int, float):
        value = str(value)
        if len(value) > 24:
            return ""
        if "e" in value:
            number = Decimal(value)
            if not -6 <= number.adjusted() <= 15:
                return ""
            value = format(number, "f")
    return value if isinstance(value, str) and ai.DECIMAL.fullmatch(value) else ""


def identity(raw):
    product = label(raw.get("product"))
    provider, scope = PRODUCTS.get(product, ("", ""))
    identifier = raw.get("id")
    checked = ai.instant(raw.get("checkedAt"))
    if (not provider or provider != raw.get("provider") or not isinstance(identifier, str)
            or not KEY.fullmatch(identifier) or portal.SECRET.search(identifier) or checked is None):
        return None
    upstream = label(raw.get("source"))
    status = raw.get("sourceStatus")
    if status not in (None, "available", "fresh", "stale", "elapsed", "ok"):
        return None
    return {
        "id": "t3-" + identifier, "provider": provider, "product": product,
        "accountAlias": label(raw.get("accountAlias")), "title": label(raw.get("title")) or scope,
        "source": f"T3 Code · {upstream or scope}", "checkedAt": checked.isoformat(),
        "sourceStatus": "stale" if status in ("stale", "elapsed") else "available", "sourceKind": "t3",
    }


def window(raw):
    item = identity(raw)
    unit = label(raw.get("unit"))
    if unit == "%":
        unit = "percent"
    if item is None or unit not in ai.UNITS:
        return None
    quantities = {field: amount(raw.get(field)) for field in ("total", "used", "remaining")}
    if unit == "percent":
        quantities = {field: "" if value and Decimal(value) > 100 else value for field, value in quantities.items()}
    reset_at = ai.instant(raw.get("nextResetAt"))
    if not reset_at and not any(quantities.values()):
        return None
    duration = raw.get("durationMinutes")
    period = label(raw.get("period"))
    return {
        **dict.fromkeys(ai.KINDS["windows"], ""), **item, **quantities, "unit": unit,
        "period": period if period in ai.PERIODS else "dynamic",
        "sourcePeriod": period,
        "sharedKey": label(raw.get("sharedKey")), "nextResetAt": reset_at.isoformat() if reset_at else "",
        "durationMinutes": duration if type(duration) is int and 0 < duration <= 525600 else None,
    }


def reset_credit(raw):
    item = identity(raw)
    if item is None:
        return None
    quantity = amount(raw.get("quantity"))
    expires_at = raw.get("expiresAt")
    exact_expiry = ai.instant(expires_at)
    date_expiry = isinstance(expires_at, str) and portal.valid_date(expires_at)
    if not ai.INTEGER.fullmatch(quantity):
        quantity = ""
    if not quantity and exact_expiry is None and not date_expiry:
        return None
    return {**item, "quantity": quantity,
            "expiresAt": exact_expiry.isoformat() if exact_expiry else expires_at if date_expiry else ""}


def fresh(row, now):
    checked = ai.instant(row["checkedAt"])
    if checked is None or not -timedelta(seconds=90) <= now - checked <= timedelta(days=1):
        return None
    if now - checked > timedelta(minutes=15):
        return {**row, "sourceStatus": "stale"}
    return row


def read_snapshot(path=None):
    return portal.read_snapshot(SNAPSHOT if path is None else path, limit=256 * 1024)


SOURCE_STATUS = {
    "available": "已同步额度观测", "stale": "保留上次观测，等待同步",
    "not_exposed": "本机 T3 当前未提供该产品的额度接口", "unsupported": "该 T3 实例当前不提供订阅额度",
    "no_data": "该实例当前没有额度读数", "elapsed": "已到上次记录的刷新点，等待新观测",
    "error": "最近一次同步未取得额度",
}


def source_coverage(snapshot, now=None):
    now = now or datetime.now(timezone.utc)
    collected = ai.instant(snapshot.get("collectedAt"))
    if type(snapshot.get("schemaVersion")) is not int or snapshot["schemaVersion"] != 1 or collected is None:
        return {"collectedAt": "", "status": "unavailable", "entries": []}
    if collected > now + timedelta(seconds=90):
        return {"collectedAt": "", "status": "unavailable", "entries": []}
    stale = now - collected > timedelta(minutes=15)
    result = {"collectedAt": collected.isoformat(), "status": "stale" if stale else "available", "entries": []}
    items = snapshot.get("sources")
    if isinstance(items, list):
        for value in items[:40]:
            row = portal.object_or_empty(value)
            product = label(row.get("product"))
            provider, title = PRODUCTS.get(product, ("", ""))
            status = label(row.get("sourceStatus"))
            identifier = label(row.get("id"), limit=64)
            as_of = ai.instant(row.get("checkedAt"))
            if (not provider or provider != row.get("provider") or status not in SOURCE_STATUS
                    or not KEY.fullmatch(identifier)):
                continue
            if status == "available" and (stale or as_of is None or now - as_of > timedelta(minutes=15)):
                status = "stale"
            number = row.get("reportedWindowCount")
            result["entries"].append({"id": identifier, "provider": provider, "product": product, "title": title,
                "accountAlias": label(row.get("accountAlias")), "sourceStatus": status, "reason": SOURCE_STATUS[status],
                "checkedAt": as_of.isoformat() if as_of else "",
                "reportedWindowCount": number if type(number) is int and 0 <= number <= 24 else None})
    return result


def read(native, path=None, now=None, *, snapshot=None):
    now = now or datetime.now(timezone.utc)
    snapshot = read_snapshot(path) if snapshot is None else snapshot
    result = ai.projected_observations(native, now)
    credits = []
    if type(snapshot.get("schemaVersion")) is not int or snapshot["schemaVersion"] != 1:
        return result, credits
    codex_buckets = {row["durationMinutes"]: i for i, row in enumerate(result)}
    ids = {row["id"] for row in result}
    windows = snapshot.get("windows")
    if isinstance(windows, list):
        for data in windows[:24]:
            raw = portal.object_or_empty(data)
            item = window(raw)
            item = fresh(item, now) if item is not None else None
            if item is None or item["id"] in ids:
                continue
            ids.add(item["id"])
            if item["product"] != "codex" or raw.get("localCodexMatch") == "distinct":
                result.append(item)
                continue
            duration = item["durationMinutes"]
            if duration not in codex_buckets and (duration is not None or not codex_buckets):
                codex_buckets[duration] = len(result)
                result.append(item)
                continue
            if duration in codex_buckets and raw.get("localCodexMatch") == "same":
                index = codex_buckets[duration]
                previous = result[index]
                if (item["used"] and item["nextResetAt"]
                        and ai.instant(item["checkedAt"]) > ai.instant(previous["checkedAt"])):
                    result[index] = item
                elif item["accountAlias"]:
                    result[index] = {**previous, "accountAlias": item["accountAlias"], "product": "codex"}
    entries = snapshot.get("resetCredits")
    if isinstance(entries, list):
        for data in entries[:12]:
            item = reset_credit(portal.object_or_empty(data))
            item = fresh(item, now) if item is not None else None
            if item is None or item["id"] in ids:
                continue
            ids.add(item["id"])
            credits.append(item)
    return result, credits
