"""Private AI allowance and reset-card records for the account owner."""

from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
import re

import portal


PATH = portal.BASE + "ai-usage"
KINDS = {
    "plans": {"provider": 6, "alias": 100, "planName": 100, "endsAt": 35, "notes": 400},
    "windows": {"planId": 36, "title": 100, "unit": 12, "total": 24, "used": 24, "remaining": 24,
                "period": 12, "intervalMinutes": 8, "anchorAt": 35, "nextResetAt": 35, "sharedKey": 80,
                "source": 100, "checkedAt": 35, "notes": 400},
    "cards": {"planId": 36, "windowId": 36, "title": 100, "quantity": 7, "expiresAt": 35,
              "rules": 400, "notes": 400},
}
PROVIDERS = {"gpt", "claude", "gemini"}
UNITS = {"percent", "requests", "messages", "tokens", "credits", "other"}
PERIODS = {"", "fixed", "rolling", "dynamic", "custom"}
DECIMAL = re.compile(r"(?:0|[1-9][0-9]{0,15})(?:\.[0-9]{1,6})?")
INTEGER = re.compile(r"(?:0|[1-9][0-9]{0,6})")
DATETIME = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
                      r"(?::[0-9]{2}(?:\.[0-9]{1,6})?)?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])")

RequestError = portal.RequestError


def initialize():
    with closing(portal.database()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS portal_card_uses (
                id TEXT PRIMARY KEY, card_id TEXT NOT NULL, plan_id TEXT NOT NULL,
                window_id TEXT NOT NULL, submitted_version INTEGER NOT NULL,
                used_at TEXT NOT NULL, recorded_at TEXT NOT NULL, notes TEXT NOT NULL
            )
        """)
        db.execute("CREATE INDEX IF NOT EXISTS portal_card_use_card ON portal_card_uses (card_id)")


def instant(value):
    if not isinstance(value, str) or not DATETIME.fullmatch(value):
        return None
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
        # Reserve room for arithmetic/conversion at both edges of the datetime range.
        return result if 2 <= result.year <= 9997 else None
    except ValueError:
        return None


def checked_time(value, *, date_only=False):
    if not value or (date_only and portal.valid_date(value)):
        return value
    parsed = instant(value)
    if parsed is None:
        raise RequestError(400, "invalid_timestamp")
    return parsed.isoformat()


def check_item(kind, raw):
    item = portal.checked_fields(KINDS[kind], raw)
    if kind == "plans":
        if item["provider"] not in PROVIDERS or not item["alias"]:
            raise RequestError(400, "provider_and_alias_required")
        item["endsAt"] = checked_time(item["endsAt"], date_only=True)
    elif kind == "windows":
        check_window(item)
    else:
        if not item["title"] or not INTEGER.fullmatch(item["quantity"]):
            raise RequestError(400, "card_title_and_quantity_required")
        item["expiresAt"] = checked_time(item["expiresAt"], date_only=True)
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def check_window(item):
    if not item["title"] or not item["planId"] or item["unit"] not in UNITS:
        raise RequestError(400, "plan_title_and_unit_required")
    numbers = [item[key] for key in ("total", "used", "remaining")]
    if any(value and not DECIMAL.fullmatch(value) for value in numbers):
        raise RequestError(400, "invalid_quantity")
    total, used, remaining = (Decimal(value) if value else None for value in numbers)
    if item["unit"] == "percent" and any(value is not None and value > 100 for value in (total, used, remaining)):
        raise RequestError(400, "invalid_percent")
    # Keep observed over-quota usage and independently rounded values as entered.
    if item["period"] not in PERIODS:
        raise RequestError(400, "invalid_period")
    if item["intervalMinutes"] and (not INTEGER.fullmatch(item["intervalMinutes"])
                                     or not 0 < int(item["intervalMinutes"]) <= 525600):
        raise RequestError(400, "invalid_interval_minutes")
    for key in ("anchorAt", "nextResetAt", "checkedAt"):
        item[key] = checked_time(item[key])
    if not item["source"]:
        item["source"] = "manual"


def linked_item(db, kind, item_id, *, active=False):
    if not item_id:
        return None
    if not portal.UUID.fullmatch(item_id):
        raise RequestError(400, "invalid_link")
    row = db.execute("SELECT * FROM portal_items WHERE kind=? AND id=?", (kind, item_id)).fetchone()
    if row is None or (active and row["archived"]):
        raise RequestError(409, "linked_item_unavailable")
    return portal.response_item(row)


def used_count(db, card_id):
    return db.execute("SELECT count(*) FROM portal_card_uses WHERE card_id=?", (card_id,)).fetchone()[0]


def validate_links(db, kind, action, identifier, old, item):
    if kind == "plans" or action == "archive":
        return
    old = old or {}
    if kind == "windows":
        if old and old["planId"] != item["planId"]:
            raise RequestError(409, "window_plan_is_fixed")
        linked_item(db, "plans", item["planId"], active=not old or action == "restore")
    else:
        plan_id, window_id = item["planId"], item["windowId"]
        plan = linked_item(db, "plans", plan_id, active=plan_id != old.get("planId") or action == "restore")
        window = linked_item(db, "windows", window_id, active=window_id != old.get("windowId") or action == "restore")
        if window and plan and window["planId"] != plan["id"]:
            raise RequestError(409, "window_plan_mismatch")
        if int(item["quantity"]) < used_count(db, identifier):
            raise RequestError(409, "quantity_below_recorded_uses")


def countdown(row, now):
    reported = instant(row["nextResetAt"])
    if reported is not None and reported > now:
        return {"effectiveResetAt": reported.isoformat(), "resetState": "confirmed", "resetBasis": "reported"}
    anchor = instant(row["anchorAt"])
    interval_text = row["intervalMinutes"]
    if row["period"] == "fixed" and anchor and interval_text:
        interval = timedelta(minutes=int(interval_text))
        periods = max(0, (now - anchor) // interval + 1)
        target = anchor + periods * interval
        return {"effectiveResetAt": target.isoformat(), "resetState": "estimated", "resetBasis": "fixed_rule"}
    return {"effectiveResetAt": "", "resetState": "needs_review" if reported else "unknown", "resetBasis": ""}


def allowance(row, now):
    used, remaining = row["used"], row["remaining"]
    if row["total"] and used and not remaining and Decimal(used) <= Decimal(row["total"]):
        remaining = format(Decimal(row["total"]) - Decimal(used), "f")
    if row["total"] and remaining and not used and Decimal(remaining) <= Decimal(row["total"]):
        used = format(Decimal(row["total"]) - Decimal(remaining), "f")
    return {**row, "effectiveUsed": used, "effectiveRemaining": remaining, **countdown(row, now)}


def card_view(item, count):
    return {**item, "usedCount": count, "remainingCount": int(item["quantity"]) - count}


def use_view(row):
    return {"id": row["id"], "cardId": row["card_id"], "planId": row["plan_id"], "windowId": row["window_id"],
            "usedAt": row["used_at"], "recordedAt": row["recorded_at"], "notes": row["notes"]}


def card_usage(request, authorize):
    if set(request) != {"action", "id", "version", "requestId", "usedAt", "notes"}:
        raise RequestError(400, "invalid_request")
    identifier, version, receipt = (request[key] for key in ("id", "version", "requestId"))
    if (not isinstance(identifier, str) or not portal.UUID.fullmatch(identifier)
            or not isinstance(receipt, str) or not portal.UUID.fullmatch(receipt)
            or type(version) is not int or not 1 <= version < 2**53 - 1):
        raise RequestError(400, "invalid_request")
    event = portal.checked_fields({"usedAt": 35, "notes": 400}, {key: request[key] for key in ("usedAt", "notes")})
    when = instant(event["usedAt"])
    now = datetime.now(timezone.utc)
    if when is None or when > now:
        raise RequestError(400, "invalid_use_timestamp")
    with closing(portal.database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not authorize():
            raise RequestError(403, "paired_same_origin_required")
        card = linked_item(db, "cards", identifier)
        existing = db.execute("SELECT * FROM portal_card_uses WHERE id=?", (receipt,)).fetchone()
        count = used_count(db, identifier)
        if existing is not None:
            if (existing["card_id"] != identifier or existing["submitted_version"] != version
                    or instant(existing["used_at"]) != when or existing["notes"] != event["notes"]):
                raise RequestError(409, "request_id_conflict")
            return {"item": card_view(card, count), "use": use_view(existing)}
        if card["version"] != version:
            return 409, {"error": "version_conflict", "item": card_view(card, count)}
        if card["archived"]:
            raise RequestError(409, "card_archived")
        if count >= int(card["quantity"]):
            raise RequestError(409, "no_cards_remaining")
        expires = instant(card["expiresAt"])
        if expires is not None and when >= expires:
            raise RequestError(409, "card_expired_at_use")
        plan_id = card["planId"]
        if card["windowId"] and not plan_id:
            plan_id = linked_item(db, "windows", card["windowId"])["planId"]
        db.execute("INSERT INTO portal_card_uses VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                   (receipt, identifier, plan_id, card["windowId"], version, when.isoformat(),
                    now.isoformat(), event["notes"]))
        db.execute("UPDATE portal_items SET version=version+1 WHERE kind='cards' AND id=?", (identifier,))
        saved = db.execute("SELECT * FROM portal_card_uses WHERE id=?", (receipt,)).fetchone()
        return {"item": card_view({**card, "version": version + 1}, count + 1), "use": use_view(saved)}


def change(request, authorize):
    kind = request.get("collection")
    if not isinstance(kind, str) or kind not in KINDS:
        raise RequestError(400, "invalid_collection")
    payload = {key: value for key, value in request.items() if key != "collection"}
    if kind == "cards" and payload.get("action") == "use":
        return card_usage(payload, authorize)
    result = portal.change(kind, payload, authorize=authorize, check_item=check_item, validate=validate_links)
    if kind == "cards":
        body = result[1] if isinstance(result, tuple) else result
        with closing(portal.database()) as db:
            db.execute("BEGIN")
            current = linked_item(db, "cards", body["item"]["id"])
            body["item"] = card_view(current, used_count(db, current["id"]))
    return result


def codex_observations(credentials):
    resources = portal.read_snapshot(credentials / "portal-resources.json")
    source = portal.object_or_empty(resources.get("aiUsage"))
    if (source.get("source") != "codex_app_server" or source.get("status") not in ("available", "stale")
            or instant(source.get("observedAt")) is None):
        return []
    windows = portal.object_or_empty(source.get("subscription")).get("windows")
    if not isinstance(windows, list):
        return []
    rows = []
    titles = {300: "Codex · 5 小时窗口", 10080: "Codex · 7 天窗口"}
    for row in windows[:2]:
        row = portal.object_or_empty(row)
        duration, usage = row.get("durationMinutes"), row.get("usedPercent")
        if type(duration) is not int or duration not in titles:
            continue
        reset = instant(row.get("resetsAt"))
        used = format(Decimal(str(usage)), "f") if type(usage) in (int, float) and 0 <= usage <= 100 else ""
        if not used and reset is None:
            continue
        rows.append({
            **dict.fromkeys(KINDS["windows"], ""), "id": f"codex-{duration}", "provider": "gpt",
            "title": titles[duration], "unit": "percent", "total": "100" if used else "", "used": used,
            "period": "dynamic", "nextResetAt": reset.isoformat() if reset else "",
            "checkedAt": source["observedAt"], "sharedKey": f"codex-{duration}",
            "durationMinutes": duration,
            "source": "Codex App Server · 订阅额度", "sourceStatus": source["status"],
            "notes": "和 ChatGPT 网页消息额度分别核对。",
        })
    return rows


def projected_observations(rows, now):
    projected = []
    for row in rows:
        checked = instant(row["checkedAt"])
        if checked is None or not -timedelta(seconds=90) <= now - checked <= timedelta(days=1):
            continue
        if now - checked > timedelta(minutes=15 if row.get("sourceKind") == "t3" else 6):
            row = {**row, "sourceStatus": "stale"}
        projected.append(allowance(row, now))
    return projected


def view(writable, observed=(), observed_reset_credits=(), weekly_values=()):
    now = datetime.now(timezone.utc)
    result = {"writable": writable, "serverNow": now.isoformat(timespec="milliseconds")}
    with closing(portal.database()) as db, db:
        db.execute("BEGIN")
        for kind in KINDS:
            rows = db.execute("SELECT * FROM portal_items WHERE kind=? ORDER BY archived, rowid DESC", (kind,))
            result[kind] = [portal.response_item(row) for row in rows]
        counts = dict(db.execute("SELECT card_id, count(*) FROM portal_card_uses GROUP BY card_id"))
        uses = db.execute("SELECT * FROM portal_card_uses ORDER BY used_at DESC, rowid DESC")
        result["uses"] = sorted((use_view(row) for row in uses), key=lambda event: instant(event["usedAt"]), reverse=True)
    result["windows"] = [allowance(item, now) for item in result["windows"]]
    result["cards"] = [card_view(item, counts.get(item["id"], 0)) for item in result["cards"]]
    result["observed"] = projected_observations(observed, now)
    result["observedResetCredits"] = list(observed_reset_credits)
    result["weeklyValues"] = list(weekly_values)
    return result
