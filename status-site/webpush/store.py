"""DediOne's subscription and delivery state."""

from contextlib import closing, contextmanager
import sqlite3
from uuid import uuid4

from .common import TEST_TTL, endpoint_id, encode


DATABASE = "/var/lib/cloudops-webpush-subscriptions/subscriptions.db"
MAX_SUBSCRIPTIONS = 8
TEST_DEVICE_WINDOW = 300
TEST_GLOBAL_WINDOW = 600
TEST_GLOBAL_LIMIT = 3
TEST_ATTEMPT_TIMEOUT = 70


@contextmanager
def database(path=DATABASE):
    with closing(sqlite3.connect(path, timeout=4)) as db:
        db.execute("PRAGMA secure_delete = ON")
        db.executescript("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                slot TEXT PRIMARY KEY,
                recipient TEXT NOT NULL UNIQUE,
                payload BLOB NOT NULL,
                registered INTEGER NOT NULL,
                expires INTEGER
            );
            CREATE TABLE IF NOT EXISTS deliveries (
                recipient TEXT NOT NULL,
                event TEXT NOT NULL,
                attempted INTEGER NOT NULL,
                PRIMARY KEY (recipient, event)
            );
            CREATE TABLE IF NOT EXISTS push_tests (
                id TEXT PRIMARY KEY,
                slot TEXT NOT NULL,
                recipient TEXT NOT NULL,
                created INTEGER NOT NULL,
                state TEXT NOT NULL,
                changed INTEGER NOT NULL
            );
        """)
        yield db


def register(db, slot, value, now):
    expiry = value["expirationTime"]
    if expiry is not None and expiry <= now * 1000:
        raise ValueError("subscription_expired")
    recipient = endpoint_id(value["endpoint"])
    payload = encode(value)
    with db:
        db.execute("BEGIN IMMEDIATE")
        prune_subscriptions(db, now)
        previous = db.execute("SELECT registered FROM subscriptions WHERE recipient=?", (recipient,)).fetchone()
        db.execute("UPDATE push_tests SET state='unavailable', changed=? WHERE state='queued' "
                   "AND (slot=? OR recipient=?) AND NOT EXISTS ("
                   "SELECT 1 FROM subscriptions WHERE slot=? AND recipient=? AND payload=?)",
                   (now, slot, recipient, slot, recipient, payload))
        db.execute("DELETE FROM subscriptions WHERE slot=? OR recipient=?", (slot, recipient))
        if db.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] >= MAX_SUBSCRIPTIONS:
            raise ValueError("subscription_limit")
        db.execute("INSERT INTO subscriptions VALUES (?, ?, ?, ?, ?)",
                   (slot, recipient, payload, previous[0] if previous else now, expiry))


def revoke(db, slot):
    with db:
        db.execute("DELETE FROM subscriptions WHERE slot=?", (slot,))
        db.execute("UPDATE push_tests SET state='unavailable' WHERE slot=? AND state='queued'", (slot,))


def enabled(db, slot, now):
    return db.execute("SELECT 1 FROM subscriptions WHERE slot=? AND (expires IS NULL OR expires>?)",
                      (slot, now * 1000)).fetchone() is not None


def prune_subscriptions(db, now):
    db.execute("DELETE FROM subscriptions WHERE expires<=?", (now * 1000,))


def candidates(db, now, event_at):
    with db:
        prune_subscriptions(db, now)
        db.execute("DELETE FROM deliveries WHERE attempted<?", (now - 7 * 86400,))
        return [recipient for (recipient,) in db.execute(
            "SELECT recipient FROM subscriptions WHERE registered<=? ORDER BY registered, recipient", (event_at,)
        )]


def claim_attempt(db, recipient, event, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT payload FROM subscriptions WHERE recipient=? AND (expires IS NULL OR expires>?)",
                         (recipient, now * 1000)).fetchone()
        if row is None:
            return None
        # Record the attempt before I/O. A lost reply cannot cause a duplicate notification.
        claim = db.execute("INSERT OR IGNORE INTO deliveries VALUES (?, ?, ?)", (recipient, event, now))
        return row[0] if claim.rowcount else None


def remove_if_unchanged(db, recipient, payload):
    with db:
        db.execute("DELETE FROM subscriptions WHERE recipient=? AND payload=?", (recipient, payload))


def expire_tests(db, now):
    db.execute("UPDATE push_tests SET state='expired', changed=? WHERE state='queued' AND created<=?",
               (now, now - TEST_TTL))
    db.execute("UPDATE push_tests SET state='unconfirmed', changed=? WHERE state='attempting' AND changed<=?",
               (now, now - TEST_ATTEMPT_TIMEOUT))
    db.execute("UPDATE push_tests SET state='unavailable', changed=? WHERE state='queued' AND NOT EXISTS ("
               "SELECT 1 FROM subscriptions WHERE slot=push_tests.slot AND recipient=push_tests.recipient "
               "AND (expires IS NULL OR expires>?))", (now, now * 1000))
    db.execute("DELETE FROM push_tests WHERE created<?", (now - 86400,))


def test_status(db, slot, now):
    row = db.execute("SELECT id, state, created, changed FROM push_tests WHERE slot=? "
                     "AND created>=? ORDER BY created DESC LIMIT 1", (slot, now - 86400)).fetchone()
    if row is None:
        return None
    ident, state, created, changed = row
    if state == "queued" and created + TEST_TTL <= now:
        state = "expired"
    elif state == "attempting" and changed + TEST_ATTEMPT_TIMEOUT <= now:
        state = "unconfirmed"
    return {"id": ident, "state": state, "at": created}


def queue_test(db, slot, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        expire_tests(db, now)
        row = db.execute("SELECT recipient FROM subscriptions WHERE slot=? AND (expires IS NULL OR expires>?)",
                         (slot, now * 1000)).fetchone()
        if row is None:
            return {"ok": False, "error": "push_subscription_required"}
        recipient = row[0]
        last = db.execute("SELECT MAX(created) FROM push_tests WHERE slot=? OR recipient=?", (slot, recipient)).fetchone()[0]
        global_last = db.execute("SELECT created FROM push_tests WHERE created>? ORDER BY created DESC LIMIT 1 OFFSET ?",
                                 (now - TEST_GLOBAL_WINDOW, TEST_GLOBAL_LIMIT - 1)).fetchone()
        retry_at = max(last + TEST_DEVICE_WINDOW if last is not None else now,
                       global_last[0] + TEST_GLOBAL_WINDOW if global_last else now)
        if retry_at > now:
            return {"ok": False, "error": "push_test_rate_limited", "retryAfter": min(retry_at - now, TEST_GLOBAL_WINDOW)}
        ident = uuid4().hex
        db.execute("INSERT INTO push_tests VALUES (?, ?, ?, ?, 'queued', ?)", (ident, slot, recipient, now, now))
        return {"ok": True, "enabled": True, "test": {"id": ident, "state": "queued", "at": now}}


def claim_test(db, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        expire_tests(db, now)
        row = db.execute("SELECT t.id, t.recipient, t.created, s.payload FROM push_tests t "
                         "JOIN subscriptions s ON s.slot=t.slot AND s.recipient=t.recipient "
                         "WHERE t.state='queued' ORDER BY t.created, t.id LIMIT 1").fetchone()
        if row is None:
            return None
        ident, recipient, created, payload = row
        db.execute("UPDATE push_tests SET state='attempting', changed=? WHERE id=?", (now, ident))
        return {"type": "device-push-test", "id": ident, "event": "test", "at": created}, recipient, payload


def finish_test(db, ident, state, now):
    with db:
        db.execute("UPDATE push_tests SET state=?, changed=? WHERE id=? AND state='attempting'", (state, now, ident))
