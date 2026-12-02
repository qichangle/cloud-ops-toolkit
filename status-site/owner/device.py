"""Issue short-lived pairing tickets over SSH and validate remembered browser sessions."""
from collections import deque
from contextlib import closing, contextmanager
import hashlib
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import time

import ai_usage_portal
import device_access
import jobs
import manage
import portal
import portal_cc_switch
import portal_t3
import portal_week_value
import traffic_records

PHONE_POLICY_ABI = 1

DB = "/var/lib/cloudops-device/sessions.db"
ORIGIN = os.environ.get("CLOUDOPS_PANEL_ORIGIN", "https://panel.example.invalid")
COOKIE = "__Host-cloudops_view"
PHONE_COOKIE = "__Host-cloudops_phone_pending"
TOKEN = re.compile(r"[a-f0-9]{64}")
DEVICE_ID = re.compile(r"[a-f0-9]{32}")
PAIR_CODE = re.compile(r"[0-9]{6}")
TICKET_TTL = 120
SESSION_TTL = 30 * 86400
PHONE_PAIR_TTL = 180
PHONE_ATTEMPTS = 5
PHONE_RATES = {"invite": 6, "approve": 12, "revoke": 12, "request": 40, "finish": 120, "push": 12}
PHONE_REQUESTS = {action: deque() for action in PHONE_RATES}
PHONE_RATE_LOCK = threading.Lock()
PUSH_LOCK = threading.Lock()


def digest(value):
    return hashlib.sha256(value.encode("ascii")).digest()


def issue(db, kind, lifetime):
    value = secrets.token_hex(32)
    db.execute("INSERT INTO grants VALUES (?, ?, ?)", (digest(value), kind, int(time.time()) + lifetime))
    return value


def claim(ticket):
    if not TOKEN.fullmatch(ticket):
        return None
    with closing(sqlite3.connect(DB)) as db, db:
        consumed = db.execute("DELETE FROM grants WHERE hash=? AND kind='ticket' AND expires>?",
                              (digest(ticket), int(time.time())))
        if not consumed.rowcount:
            return None
        return issue(db, "session", SESSION_TTL)


def cookie_hash(raw_cookie, name):
    jar = SimpleCookie()
    try:
        jar.load(raw_cookie)
    except CookieError:
        return None
    cookie = jar.get(name)
    if not cookie or not TOKEN.fullmatch(cookie.value):
        return None
    return digest(cookie.value)


def session_kind(db, signature, current):
    if signature is not None:
        row = db.execute("SELECT kind FROM grants WHERE hash=? AND kind IN ('session','phone') AND expires>?",
                         (signature, current)).fetchone()
        return row[0] if row else None
    return None


def permitted(raw_cookie):
    signature = cookie_hash(raw_cookie, COOKIE)
    if signature is None:
        return False
    with closing(sqlite3.connect(DB)) as db:
        return session_kind(db, signature, int(time.time())) is not None


def push_session_kind(signature):
    if not isinstance(signature, bytes) or len(signature) != 32:
        return None
    try:
        with closing(sqlite3.connect(DB)) as db:
            return session_kind(db, signature, int(time.time()))
    except sqlite3.Error:
        return None


def push_session_active(signature):
    """Check that a digest still belongs to an active paired session."""
    return push_session_kind(signature) is not None


def initialize_sessions():
    with closing(sqlite3.connect(DB)) as db, db:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS grants (hash BLOB PRIMARY KEY, kind TEXT NOT NULL, expires INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS phone_invites (
                id TEXT PRIMARY KEY, ticket BLOB UNIQUE NOT NULL, owner BLOB UNIQUE NOT NULL,
                expires INTEGER NOT NULL, pending BLOB UNIQUE, name TEXT, code BLOB,
                attempts INTEGER NOT NULL DEFAULT 0, approved INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS phones (
                id TEXT PRIMARY KEY, session BLOB UNIQUE NOT NULL, name TEXT NOT NULL,
                created INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS push_revocations (session BLOB PRIMARY KEY);
        """)


@contextmanager
def phone_transaction():
    with closing(sqlite3.connect(DB)) as db, db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN IMMEDIATE")
        yield db, int(time.time())


def require_desktop(db, signature, current):
    if session_kind(db, signature, current) != "session":
        raise manage.RequestError(403, "desktop_session_required")


def phone_rate(action):
    with PHONE_RATE_LOCK:
        recent = PHONE_REQUESTS[action]
        current = time.monotonic()
        while recent and recent[0] <= current - 60:
            recent.popleft()
        if len(recent) >= PHONE_RATES[action]:
            raise manage.RequestError(429, "rate_limited")
        recent.append(current)


def session_cookie(name, value, lifetime, same_site="Lax"):
    return f"{name}={value}; Max-Age={lifetime}; Path=/; Secure; HttpOnly; SameSite={same_site}"


def phone_state(signature):
    with closing(sqlite3.connect(DB)) as db:
        db.row_factory = sqlite3.Row
        current = int(time.time())
        enabled = session_kind(db, signature, current) == "session"
        if not enabled:
            return {"canPair": False, "devices": [], "invite": None}
        devices = db.execute("""
            SELECT phones.id, phones.name, phones.created, grants.expires
            FROM phones JOIN grants ON grants.hash=phones.session
            WHERE grants.kind='phone' AND grants.expires>? ORDER BY phones.created DESC, phones.id
        """, (current,)).fetchall()
        row = db.execute("SELECT id, name, expires, approved FROM phone_invites WHERE owner=? AND expires>?",
                         (signature, current)).fetchone()
    invite = None
    if row:
        phase = "approved" if row["approved"] else ("scanned" if row["name"] else "waiting")
        invite = {"id": row["id"], "name": row["name"], "expires": row["expires"], "phase": phase}
    return {"canPair": True, "devices": [dict(device) for device in devices], "invite": invite}


def create_phone_invite(signature, payload, *, lifetime=PHONE_PAIR_TTL):
    if payload:
        raise manage.RequestError(400, "invalid_phone_request")
    with phone_transaction() as (db, current):
        require_desktop(db, signature, current)
        db.execute("DELETE FROM phone_invites WHERE owner=? OR expires<=?", (signature, current))
        db.execute("DELETE FROM phones WHERE session NOT IN (SELECT hash FROM grants WHERE kind='phone' AND expires>?)",
                   (current,))
        invite_id, ticket = secrets.token_hex(16), secrets.token_hex(32)
        expires = current + lifetime
        db.execute("INSERT INTO phone_invites (id, ticket, owner, expires) VALUES (?, ?, ?, ?)",
                   (invite_id, digest(ticket), signature, expires))
    return {"ok": True, "id": invite_id, "ticket": ticket, "expires": expires}


def request_phone(signature, payload):
    if (set(payload) != {"ticket", "name"} or not isinstance(payload["ticket"], str)
            or not TOKEN.fullmatch(payload["ticket"]) or not manage.bounded_text(payload["name"], 80)
            or not payload["name"].strip() or not payload["name"].isprintable()):
        raise manage.RequestError(400, "invalid_phone_request")
    with phone_transaction() as (db, current):
        if session_kind(db, signature, current):
            raise manage.RequestError(409, "already_paired")
        invite = db.execute("SELECT * FROM phone_invites WHERE ticket=? AND expires>? AND pending IS NULL",
                            (digest(payload["ticket"]), current)).fetchone()
        if not invite or session_kind(db, invite["owner"], current) != "session":
            raise manage.RequestError(410, "invite_unavailable")
        pending = secrets.token_hex(32)
        code = f"{secrets.randbelow(1_000_000):06d}"
        db.execute("UPDATE phone_invites SET pending=?, name=?, code=? WHERE id=?",
                   (digest(pending), payload["name"].strip(), digest(invite["id"] + code), invite["id"]))
        max_age = invite["expires"] - current
    return 200, {"ok": True, "code": code, "expires": invite["expires"]}, [
        ("Set-Cookie", session_cookie(PHONE_COOKIE, pending, max_age, "Strict")),
    ]


def approve_phone(signature, payload):
    if (set(payload) != {"id", "code"} or not isinstance(payload["id"], str)
            or not DEVICE_ID.fullmatch(payload["id"]) or not isinstance(payload["code"], str)
            or not PAIR_CODE.fullmatch(payload["code"])):
        raise manage.RequestError(400, "invalid_phone_request")
    with phone_transaction() as (db, current):
        require_desktop(db, signature, current)
        invite = db.execute("""
            SELECT * FROM phone_invites WHERE id=? AND owner=? AND expires>?
                AND pending IS NOT NULL AND approved=0
        """, (payload["id"], signature, current)).fetchone()
        if not invite:
            raise manage.RequestError(410, "invite_unavailable")
        if not secrets.compare_digest(invite["code"], digest(invite["id"] + payload["code"])):
            if invite["attempts"] + 1 >= PHONE_ATTEMPTS:
                db.execute("DELETE FROM phone_invites WHERE id=?", (invite["id"],))
                return 410, {"ok": False, "error": "invite_unavailable"}
            db.execute("UPDATE phone_invites SET attempts=attempts+1 WHERE id=?", (invite["id"],))
            return 403, {"ok": False, "error": "incorrect_code"}
        db.execute("UPDATE phone_invites SET approved=1, code=NULL WHERE id=?", (invite["id"],))
    return {"ok": True}


def finish_phone(signature, pending, payload):
    if payload or pending is None:
        raise manage.RequestError(410, "invite_unavailable")
    with phone_transaction() as (db, current):
        if session_kind(db, signature, current):
            raise manage.RequestError(409, "already_paired")
        invite = db.execute("SELECT * FROM phone_invites WHERE pending=? AND expires>?", (pending, current)).fetchone()
        if not invite or session_kind(db, invite["owner"], current) != "session":
            raise manage.RequestError(410, "invite_unavailable")
        if not invite["approved"]:
            return 202, {"ok": True, "pending": True, "expires": invite["expires"]}
        token = issue(db, "phone", SESSION_TTL)
        db.execute("INSERT INTO phones VALUES (?, ?, ?, ?)",
                   (invite["id"], digest(token), invite["name"], current))
        db.execute("DELETE FROM phone_invites WHERE id=?", (invite["id"],))
    return 200, {"ok": True, "pending": False}, [
        ("Set-Cookie", session_cookie(COOKIE, token, SESSION_TTL)),
        ("Set-Cookie", session_cookie(PHONE_COOKIE, "", 0, "Strict")),
    ]


def revoke_phone(signature, payload):
    if set(payload) != {"id"} or not isinstance(payload["id"], str) or not DEVICE_ID.fullmatch(payload["id"]):
        raise manage.RequestError(400, "invalid_phone_request")
    with PUSH_LOCK:
        with phone_transaction() as (db, current):
            require_desktop(db, signature, current)
            device = db.execute("SELECT session FROM phones WHERE id=?", (payload["id"],)).fetchone()
            if not device:
                raise manage.RequestError(404, "phone_not_found")
            db.execute("DELETE FROM grants WHERE hash=? AND kind='phone'", (device["session"],))
            db.execute("DELETE FROM phones WHERE id=?", (payload["id"],))
            db.execute("INSERT OR IGNORE INTO push_revocations VALUES (?)", (device["session"],))
        cleanup = flush_push_revocation(device["session"])
    if not cleanup:
        return {"ok": True, "pushCleanup": False}
    return {"ok": True}


def revoke_push(signature):
    try:
        from webpush import control
    except ModuleNotFoundError as error:
        return error.name == "webpush"
    except Exception:
        return False
    try:
        status, data = control.revoke(signature)
        return status == 200 and data.get("ok") is True and data.get("enabled") is False
    except Exception:
        return False


def flush_push_revocation(signature):
    if not revoke_push(signature):
        return False
    try:
        with closing(sqlite3.connect(DB)) as db, db:
            db.execute("DELETE FROM push_revocations WHERE session=?", (signature,))
    except sqlite3.Error:
        return False
    return True


def retire_expired(db, current):
    db.execute("""
        INSERT OR IGNORE INTO push_revocations SELECT hash FROM grants
        WHERE expires<=? AND kind IN ('session','phone')
    """, (current,))
    db.execute("DELETE FROM grants WHERE expires<=?", (current,))


def retry_push_revocations():
    while True:
        try:
            with phone_transaction() as (db, current):
                retire_expired(db, current)
                pending = db.execute("SELECT session FROM push_revocations ORDER BY rowid LIMIT 8").fetchall()
            for row in pending:
                with PUSH_LOCK:
                    # An explicit revocation may have completed between listing and retrying.
                    with closing(sqlite3.connect(DB)) as db:
                        waiting = db.execute("SELECT 1 FROM push_revocations WHERE session=?",
                                             (row["session"],)).fetchone()
                    if waiting:
                        flush_push_revocation(row["session"])
        except sqlite3.Error:
            pass
        time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    timeout = 8

    def log_message(self, *_args):
        pass

    def reply(self, status, headers=()):
        self.send_response(status)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", "0")
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()

    def manage_reply(self, operation, *args):
        headers = []
        try:
            data = operation(*args)
            if isinstance(data, tuple):
                status, data, *extra = data
                if extra:
                    headers.extend(extra[0])
            else:
                status = 200
        except (manage.RequestError, portal.RequestError) as error:
            status, data = error.status, {"ok": False, "error": error.code}
            if status == 429:
                limit = manage.RATE_LIMITS.get(args[0]) if args else None
                headers.append(("Retry-After", str(limit[1] if limit else 60)))
        except sqlite3.Error:
            status, data = 503, {"ok": False, "error": "storage_unavailable"}
        body = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def paired_writer(self):
        cookies = self.headers.get_all("Cookie", [])
        return "Authorization" not in self.headers and len(cookies) == 1 and permitted(cookies[0])

    def manage_reader(self):
        paired = self.paired_writer()
        caddy_viewer = (self.client_address[0] == "127.0.0.1"
                        and self.headers.get_all("X-CloudOps-Viewer", []) == ["1"])
        if not paired and not caddy_viewer:
            raise manage.RequestError(403, "viewer_required")
        return paired

    def manage_get(self, read):
        paired = self.manage_reader()
        grants = self.device_grants() if paired else frozenset()
        if read == jobs.view:
            result = read(paired and (grants is None or any(":" in g for g in grants)))
            if grants is not None and paired:
                with closing(jobs.connect()) as db:
                    owned = {r[0] for r in db.execute("SELECT job_id FROM phone_job_owners WHERE actor=?", (self.job_actor(),))}
                    project_jobs = set()
                    visible = [job["id"] for job in result["jobs"]]
                    if visible and db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='project_api_v1_jobs'").fetchone():
                        placeholders = ",".join("?" for _ in visible)
                        project_jobs = {r[0] for r in db.execute(
                            f"SELECT job_id FROM project_api_v1_jobs WHERE job_id IN ({placeholders})", visible)}
                for job in result["jobs"]:
                    job["projectOwned"] = job["id"] in project_jobs
                    job["canCancelPending"] = job.get("canCancelPending", False) and job["id"] in owned and device_access.can_cancel(grants)
            result["deviceGrants"] = None if grants is None else sorted(grants)
            return result
        return read(paired and grants is None)

    def job_actor(self):
        return hashlib.sha256(b"phone-job-owner:" + self.browser_cookie(COOKIE)).digest()

    def device_grants(self):
        return device_access.grants_for(DB, self.browser_cookie(COOKIE), int(time.time()))

    def subscription_writer(self):
        return self.paired_writer() and device_access.allows(self.device_grants(), "subscriptions.edit")

    def manage_body(self):
        if (len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            raise manage.RequestError(415, "json_required")
        lengths = self.headers.get_all("Content-Length", [])
        if (len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,10}", lengths[0])
                or "Transfer-Encoding" in self.headers or "Content-Encoding" in self.headers):
            raise manage.RequestError(400, "invalid_content_length")
        length = int(lengths[0])
        if length > manage.BODY_LIMIT:
            raise manage.RequestError(413, "body_too_large")
        try:
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise ValueError("Incomplete JSON")
            data = json.loads(raw.decode("utf-8"))
        except (OSError, ValueError, RecursionError) as error:
            raise manage.RequestError(400, "invalid_json") from error
        if not isinstance(data, dict):
            raise manage.RequestError(400, "invalid_json")
        return data

    def manage_post(self, action):
        if self.headers.get_all("Origin", []) != [ORIGIN] or not self.paired_writer():
            raise manage.RequestError(403, "paired_same_origin_required")
        manage.allow_request(action)
        payload = self.manage_body()
        grants = self.device_grants()
        if action == "jobs":
            device_access.require_job(grants, payload, jobs)
            return jobs.enqueue(payload) if grants is None else jobs.enqueue(payload, actor=self.job_actor())
        elif grants is not None:
            raise manage.RequestError(403, "operation_not_granted")
        return {"update": manage.update, "sample": manage.resample}[action](payload)

    def traffic_post(self):
        if self.headers.get_all("Origin", []) != [ORIGIN] or not self.paired_writer():
            raise manage.RequestError(403, "paired_same_origin_required")
        if self.device_grants() is not None:
            raise manage.RequestError(403, "operation_not_granted")
        return traffic_records.update(self.manage_body())

    def portal_get(self, kind):
        writable = self.manage_reader()
        if writable:
            grants = self.device_grants()
            writable = grants is None or (kind == "subscriptions" and device_access.allows(grants, "subscriptions.edit"))
        observed = []
        if kind == "subscriptions":
            try:
                observed = manage.bridge("portal-subscriptions").get("observed", [])
            except manage.RequestError:
                # An unavailable snapshot must not hide the owner's manual entries.
                pass
        return portal.view(kind, writable, observed)

    def portal_post(self, kind):
        if self.headers.get_all("Origin", []) != [ORIGIN] or not self.paired_writer():
            raise portal.RequestError(403, "paired_same_origin_required")
        def authorized():
            return self.paired_writer() and (self.device_grants() is None if kind != "subscriptions"
                                             else self.subscription_writer())
        if not authorized():
            raise portal.RequestError(403, "operation_not_granted")
        return portal.change(kind, self.manage_body(), authorize=authorized)

    def ai_usage_get(self):
        writable = self.manage_reader()
        writable = writable and self.subscription_writer()
        observed = []
        try:
            observed = manage.bridge("portal-ai-usage").get("observed", [])
        except manage.RequestError:
            pass
        snapshot = portal_t3.read_snapshot()
        observed, reset_credits = portal_t3.read(observed, snapshot=snapshot)
        result = ai_usage_portal.view(writable, observed, reset_credits, portal_week_value.values(snapshot))
        return {**result, "t3Sources": portal_t3.source_coverage(snapshot), "ccSwitchUsage": portal_cc_switch.read()}

    def ai_usage_post(self):
        if self.headers.get_all("Origin", []) != [ORIGIN] or not self.paired_writer():
            raise portal.RequestError(403, "paired_same_origin_required")
        if not self.subscription_writer():
            raise portal.RequestError(403, "operation_not_granted")
        return ai_usage_portal.change(self.manage_body(), authorize=self.subscription_writer)

    def browser_cookie(self, name):
        cookies = self.headers.get_all("Cookie", [])
        return cookie_hash(cookies[0], name) if len(cookies) == 1 else None

    def phone_get(self):
        paired = self.manage_reader()
        return phone_state(self.browser_cookie(COOKIE) if paired else None)

    def phone_post(self, action):
        if self.headers.get_all("Origin", []) != [ORIGIN] or "Authorization" in self.headers:
            raise manage.RequestError(403, "same_origin_required")
        signature = self.browser_cookie(COOKIE)
        if action not in ("request", "finish"):
            with closing(sqlite3.connect(DB)) as db:
                require_desktop(db, signature, int(time.time()))
        phone_rate(action)
        payload = self.manage_body()
        if action == "finish":
            return finish_phone(signature, self.browser_cookie(PHONE_COOKIE), payload)
        return {"invite": create_phone_invite, "approve": approve_phone,
                "revoke": revoke_phone, "request": request_phone}[action](signature, payload)

    def push_request(self, change):
        if change and self.headers.get_all("Origin", []) != [ORIGIN]:
            raise manage.RequestError(403, "paired_same_origin_required")
        if not self.paired_writer():
            raise manage.RequestError(403, "paired_session_required")
        signature = self.browser_cookie(COOKIE)
        if change:
            phone_rate("push")
            payload = self.manage_body()
        with PUSH_LOCK:
            kind = push_session_kind(signature)
            if kind is None:
                raise manage.RequestError(403, "paired_session_required")
            if change and payload.get("action") == "test" and kind != "phone":
                raise manage.RequestError(403, "phone_session_required")
            try:
                from webpush import control

                result = control.change(signature, payload) if change else control.status(signature)
                if isinstance(result, tuple) and len(result) == 2:
                    status, data = result
                elif not change and isinstance(result, dict):
                    status, data = 200, result
                else:
                    raise ValueError("Invalid push response")
                if type(status) is not int or not 200 <= status <= 599 or not isinstance(data, dict):
                    raise ValueError("Invalid push response")
                if not change and data.get("ok") is True and "test" in data:
                    data = {**data, "canTest": kind == "phone"}
                json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            except Exception as error:
                raise manage.RequestError(503, "push_unavailable") from error
        return status, data

    def do_GET(self):
        if self.path == ai_usage_portal.PATH:
            return self.manage_reply(self.ai_usage_get)
        kind = portal.collection(self.path)
        if kind:
            return self.manage_reply(self.portal_get, kind)
        if self.path == "/owner/manage/traffic":
            return self.manage_reply(self.manage_get, traffic_records.view)
        if self.path == "/owner/manage/state":
            return self.manage_reply(self.manage_get, manage.state)
        if self.path == "/owner/manage/jobs":
            return self.manage_reply(self.manage_get, jobs.view)
        if self.path == "/owner/manage/phone/state":
            return self.manage_reply(self.phone_get)
        if self.path == "/owner/manage/push":
            return self.manage_reply(self.push_request, False)
        if self.path != "/verify":
            return self.reply(404)
        if permitted(self.headers.get("Cookie", "")):
            return self.reply(204)
        self.reply(401, [("WWW-Authenticate", 'Basic realm="restricted"'),
                         ("Set-Cookie", f"{COOKIE}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax")])

    def do_POST(self):
        if self.path == ai_usage_portal.PATH:
            return self.manage_reply(self.ai_usage_post)
        kind = portal.collection(self.path)
        if kind:
            return self.manage_reply(self.portal_post, kind)
        if self.path == "/owner/manage/traffic":
            return self.manage_reply(self.traffic_post)
        phones = {
            "/owner/manage/phone/invite": "invite",
            "/owner/manage/phone/approve": "approve",
            "/owner/manage/phone/revoke": "revoke",
            "/device/phone/request": "request",
            "/device/phone/finish": "finish",
        }
        if self.path in phones:
            return self.manage_reply(self.phone_post, phones[self.path])
        if self.path == "/owner/manage/push":
            return self.manage_reply(self.push_request, True)
        if self.path == "/owner/manage/update":
            return self.manage_reply(self.manage_post, "update")
        if self.path == "/owner/manage/sample":
            return self.manage_reply(self.manage_post, "sample")
        if self.path == "/owner/manage/jobs":
            return self.manage_reply(self.manage_post, "jobs")
        if self.path != "/claim":
            return self.reply(404)
        if self.headers.get("Origin") != ORIGIN or self.headers.get("Content-Type") != "text/plain":
            return self.reply(403)
        if self.headers.get("Content-Length") != "64" or self.headers.get("Transfer-Encoding"):
            return self.reply(400)
        token = claim(self.rfile.read(64).decode("ascii", "replace"))
        if not token:
            return self.reply(403)
        self.reply(204, [("Set-Cookie", session_cookie(COOKIE, token, SESSION_TTL))])


if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "serve":
        initialize_sessions()
        manage.initialize()
        try:
            portal.initialize()
            ai_usage_portal.initialize()
        except sqlite3.Error:
            print("Portal metadata database unavailable", file=sys.stderr)
        jobs.initialize()
        with ThreadingHTTPServer(("127.0.0.1", 28744), Handler) as server:
            threading.Thread(target=retry_push_revocations, daemon=True).start()
            server.serve_forever()
    elif cmd == "job-worker" and len(sys.argv) == 2:
        os.umask(0o077)
        jobs.serve_worker()
    elif cmd in ("issue", "revoke-all"):
        os.umask(0o077)
        initialize_sessions()
        with closing(sqlite3.connect(DB)) as connection, connection:
            if cmd == "issue":
                retire_expired(connection, int(time.time()))
                ticket = issue(connection, "ticket", TICKET_TTL)
            else:
                connection.execute("INSERT OR IGNORE INTO push_revocations SELECT hash FROM grants "
                                   "WHERE kind IN ('session','phone')")
                connection.execute("DELETE FROM grants")
                connection.execute("DELETE FROM phone_invites")
                connection.execute("DELETE FROM phones")
        if cmd == "issue":
            print(ticket)
    else:
        sys.exit("Unknown command")
