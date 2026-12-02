"""Private portfolio metadata and allowlisted observations for the owner portal."""

from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import sqlite3
from urllib.parse import unquote, urlsplit


DB = "/var/lib/cloudops-device/portal.db"
BASE = "/owner/manage/portal/"
FIELDS = {
    "subscriptions": {"title": 100, "price": 18, "currency": 3, "cycle": 12,
                      "renewalDate": 10, "url": 500, "notes": 400},
    "interests": {"title": 100, "url": 500, "notes": 400, "group": 60},
}
CYCLES = {"", "weekly", "monthly", "quarterly", "yearly", "one_time", "other"}
UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PRICE = re.compile(r"(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,4})?")
SECRET = re.compile(
    r"(?:bearer|password|secret|token|api[_ -]?key)\s*[:=]\s*\S|-----BEGIN [^-]*PRIVATE KEY-----|"
    r"\b(?:ya29\.|sk-(?:proj-)?[a-z0-9_-]{12,}|gh[pousr]_|github_pat_|xox[baprs]-|eyJ[A-Za-z0-9_-]+\.)",
    re.IGNORECASE,
)
ENTRY_LIMIT = 500
SNAPSHOT_LIMIT = 4 * 1024 * 1024


class RequestError(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def collection(path):
    if path.startswith(BASE) and path[len(BASE):] in FIELDS:
        return path[len(BASE):]
    return None


def database():
    db = sqlite3.connect(DB, timeout=3)
    db.row_factory = sqlite3.Row
    return db


def initialize():
    with closing(database()) as db, db:
        db.execute("""
            CREATE TABLE IF NOT EXISTS portal_items (
                kind TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
                archived INTEGER NOT NULL CHECK (archived IN (0,1)),
                payload TEXT NOT NULL, creation_hash TEXT NOT NULL,
                PRIMARY KEY (kind, id)
            )
        """)


def response_item(row):
    return {**json.loads(row["payload"]), "id": row["id"],
            "version": row["version"], "archived": bool(row["archived"])}


def view(kind, writable, observed=()):
    with closing(database()) as db:
        rows = db.execute("SELECT * FROM portal_items WHERE kind=? ORDER BY archived, rowid DESC",
                          (kind,)).fetchall()
    return {"writable": writable, "items": [response_item(row) for row in rows], "observed": list(observed)}


def valid_url(value):
    try:
        decoded = unquote(value, errors="strict")
        if (not value.startswith("https://") or "?" in value or "#" in value
                or any(not c.isprintable() or c == "\\" for c in decoded)
                or any(c.isspace() for c in value) or SECRET.search(decoded)):
            return False
        url = urlsplit(value)
        return (bool(url.hostname) and "%" not in url.netloc and "@" not in url.netloc
                and (url.port is None or 1 <= url.port <= 65535))
    except ValueError:
        return False


def valid_date(value):
    try:
        return bool(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value)) and date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def checked_fields(fields, data):
    if (not isinstance(data, dict) or not data.keys() <= fields.keys()
            or any(not isinstance(value, str) or len(value) > fields[key]
                   or (value and not value.isprintable()) or SECRET.search(value)
                   for key, value in data.items())):
        raise RequestError(400, "invalid_item")
    return {key: data.get(key, "").strip() for key in fields}


def checked_item(kind, data):
    item = checked_fields(FIELDS[kind], data)
    if not item["title"]:
        raise RequestError(400, "title_required")
    if item["url"] and not valid_url(item["url"]):
        raise RequestError(400, "invalid_url")
    if kind == "subscriptions":
        if item["price"] and not PRICE.fullmatch(item["price"]):
            raise RequestError(400, "invalid_price")
        if item["currency"] and not re.fullmatch(r"[A-Za-z]{3}", item["currency"]):
            raise RequestError(400, "invalid_currency")
        item["currency"] = item["currency"].upper()
        if item["cycle"] not in CYCLES:
            raise RequestError(400, "invalid_cycle")
        if item["renewalDate"] and not valid_date(item["renewalDate"]):
            raise RequestError(400, "invalid_renewal_date")
    return json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def change(kind, request, authorize=None, check_item=checked_item, validate=None):
    action = request.get("action")
    if action == "create":
        fields, identifier = {"action", "requestId", "item"}, request.get("requestId")
    elif action in ("update", "archive", "restore"):
        fields, identifier = {"action", "id", "version"}, request.get("id")
        if action == "update":
            fields.add("item")
        version = request.get("version")
        if type(version) is not int or not 1 <= version < 2**53 - 1:
            raise RequestError(400, "invalid_version")
    else:
        raise RequestError(400, "invalid_action")
    if set(request) != fields or not isinstance(identifier, str) or not UUID.fullmatch(identifier):
        raise RequestError(400, "invalid_request")
    payload = check_item(kind, request["item"]) if "item" in fields else None

    with closing(database()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if authorize is not None and not authorize():
            raise RequestError(403, "paired_same_origin_required")
        row = db.execute("SELECT * FROM portal_items WHERE kind=? AND id=?", (kind, identifier)).fetchone()
        if action == "create":
            digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if row is not None:
                if row["creation_hash"] != digest:
                    raise RequestError(409, "request_id_conflict")
                return {"item": response_item(row)}
            if db.execute("SELECT count(*) FROM portal_items WHERE kind=?", (kind,)).fetchone()[0] >= ENTRY_LIMIT:
                raise RequestError(409, "entry_limit")
            if validate is not None:
                validate(db, kind, action, identifier, None, json.loads(payload))
            db.execute("INSERT INTO portal_items VALUES (?, ?, 1, 0, ?, ?)", (kind, identifier, payload, digest))
        else:
            if row is None:
                raise RequestError(404, "item_not_found")
            archived = row["archived"] if action == "update" else int(action == "archive")
            payload = row["payload"] if payload is None else payload
            unchanged = archived == row["archived"] and payload == row["payload"]
            if unchanged and row["version"] in (version, version + 1):
                return {"item": response_item(row)}
            if row["version"] != version:
                return 409, {"error": "version_conflict", "item": response_item(row)}
            if validate is not None:
                validate(db, kind, action, identifier, response_item(row), json.loads(payload))
            db.execute("UPDATE portal_items SET version=version+1, archived=?, payload=? WHERE kind=? AND id=?",
                       (archived, payload, kind, identifier))
        row = db.execute("SELECT * FROM portal_items WHERE kind=? AND id=?", (kind, identifier)).fetchone()
        return {"item": response_item(row)}


def read_snapshot(path, *, limit=SNAPSHOT_LIMIT):
    try:
        with path.open("rb") as source:
            content = source.read(limit + 1)
        if len(content) <= limit:
            return object_or_empty(json.loads(content))
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def object_or_empty(value):
    return value if isinstance(value, dict) else {}


def timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}(?:\.[0-9]{1,9})?(?:Z|[+-][0-9]{2}:[0-9]{2})", value):
        return ""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except ValueError:
        return ""


def observation(identifier, title, source, as_of, detail):
    return {**dict.fromkeys(FIELDS["subscriptions"], ""), "id": identifier, "title": title,
            "source": source, "asOf": as_of, "detail": detail}


def observations(credentials):
    assets = read_snapshot(credentials / "owner-snapshot.json")
    resources = read_snapshot(credentials / "portal-resources.json")
    rows = []
    network = object_or_empty(assets.get("network"))
    relay = object_or_empty(network.get("emergencyUsage"))
    relay_as_of = timestamp(relay.get("checkedAt"))
    if relay_as_of:
        detail = "已发布的备用线路套餐统计。"
        total, remaining, expires = (relay.get(key) for key in ("total", "remainingBytes", "expire"))
        if type(total) is int and type(remaining) is int and 0 <= remaining <= total < 2**63 and total > 0:
            detail += f" 剩余 {remaining / 10**9:.2f} GB，共 {total / 10**9:.2f} GB。"
        if type(expires) is int and 0 < expires < 4102444800:
            expiry = datetime.fromtimestamp(expires, timezone(timedelta(hours=8))).date()
            detail += f" 套餐到期日 {expiry.isoformat()}（北京时间）。"
        rows.append(observation("network-emergency", "备用线路套餐", "服务商套餐响应头", relay_as_of, detail))

    ai = object_or_empty(resources.get("aiUsage"))
    ai_as_of = timestamp(ai.get("observedAt"))
    windows = object_or_empty(ai.get("subscription")).get("windows")
    if ai_as_of and isinstance(windows, list):
        usage = []
        labels = {300: "5 小时窗口", 10080: "7 天窗口"}
        for window in windows:
            window = object_or_empty(window)
            minutes, used = window.get("durationMinutes"), window.get("usedPercent")
            if type(minutes) is int and minutes in labels and type(used) in (int, float) and 0 <= used <= 100:
                usage.append(f"{labels[minutes]}已用 {used:g}%")
        if usage:
            rows.append(observation("codex-usage", "ChatGPT / Codex", "Codex 已发布订阅用量", ai_as_of,
                                    "、".join(usage) + "。用量窗口与套餐价格分别记录。"))
    return rows
