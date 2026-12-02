"""Store A1's bounded, redacted alert observations on DediOne."""

import hashlib

from .common import ALERT_LEASE_TTL, ALERT_SUBJECTS, ALERT_TTL, COLLECTOR_SUBJECTS, EXPIRY_SUBJECTS, SLOT
from .store import MAX_SUBSCRIPTIONS


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS owner_alert_cursor (
            singleton INTEGER PRIMARY KEY CHECK (singleton=1),
            observed INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS owner_alert_leases (
            slot TEXT PRIMARY KEY,
            expires INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS owner_alert_level (
            subject TEXT PRIMARY KEY,
            scope INTEGER NOT NULL,
            level TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS owner_alert_pending (
            subject TEXT NOT NULL,
            recipient TEXT NOT NULL,
            slot TEXT NOT NULL,
            event TEXT NOT NULL,
            id TEXT NOT NULL,
            at INTEGER NOT NULL,
            expires INTEGER NOT NULL,
            PRIMARY KEY (subject, recipient)
        );
    """)


def transition(subject, previous, scope, level):
    if previous is None:
        return level, None if level == "normal" else level
    old_scope, old_level = previous
    if scope != old_scope:
        recovery = subject in EXPIRY_SUBJECTS and scope > old_scope and old_level != "normal"
        return level, ("recovery" if recovery else None) if level == "normal" else level
    if level == "normal" and old_level != "normal":
        return level, "recovery"
    if level == "near" and old_level == "critical":
        return old_level, None
    return level, level if level != old_level else None


def validate(request, now):
    if set(request) != {"action", "at", "leases", "signals"}:
        raise ValueError("invalid_observation")
    at, leases, signals = request["at"], request["leases"], request["signals"]
    if type(at) is not int or not 0 < at or abs(at - now) > 45:
        raise ValueError("invalid_observation_time")
    if not isinstance(leases, dict) or len(leases) > MAX_SUBSCRIPTIONS:
        raise ValueError("invalid_alert_leases")
    for slot, expiry in leases.items():
        if not SLOT.fullmatch(slot) or type(expiry) is not int or not at < expiry <= at + ALERT_LEASE_TTL:
            raise ValueError("invalid_alert_lease")
    if not isinstance(signals, dict) or signals.keys() - ALERT_SUBJECTS:
        raise ValueError("invalid_alert_signals")
    for subject, observation in signals.items():
        if not isinstance(observation, list) or len(observation) != 3:
            raise ValueError("invalid_alert_observation")
        level, scope, expiry = observation
        if (level not in ("normal", "near", "critical") or type(scope) is not int
                or not 0 <= scope <= 253402300799 or (scope == 0) != (subject in COLLECTOR_SUBJECTS)
                or type(expiry) is not int or not at < expiry <= at + ALERT_TTL
                or (subject in COLLECTOR_SUBJECTS and level == "near")):
            raise ValueError("invalid_alert_observation")
    return at, leases, signals


def queue(db, subject, event, at, expiry):
    identity = hashlib.sha256(f"owner-alert:{subject}:{event}:{at}".encode("ascii")).hexdigest()[:32]
    db.execute("INSERT INTO owner_alert_pending "
               "SELECT ?, s.recipient, s.slot, ?, ?, ?, ? FROM subscriptions s "
               "JOIN owner_alert_leases l ON s.slot=l.slot "
               "WHERE l.expires>? AND s.registered<=? AND (s.expires IS NULL OR s.expires>?)",
               (subject, event, identity, at, expiry, at, at, at * 1000))


def observe(db, request, now):
    at, leases, signals = validate(request, now)
    initialize(db)
    with db:
        db.execute("BEGIN IMMEDIATE")
        prior = db.execute("SELECT observed FROM owner_alert_cursor WHERE singleton=1").fetchone()
        if prior is not None and at <= prior[0]:
            return {"ok": True}
        db.execute("INSERT INTO owner_alert_cursor VALUES (1,?) "
                   "ON CONFLICT(singleton) DO UPDATE SET observed=excluded.observed", (at,))
        db.execute("DELETE FROM owner_alert_leases")
        db.executemany("INSERT INTO owner_alert_leases VALUES (?,?)", leases.items())
        db.execute("DELETE FROM owner_alert_pending WHERE expires<=? OR NOT EXISTS ("
                   "SELECT 1 FROM owner_alert_leases WHERE slot=owner_alert_pending.slot AND expires>?)", (now, now))
        for subject in sorted(ALERT_SUBJECTS):
            observation = signals.get(subject)
            if observation is None or observation[2] <= now:
                db.execute("DELETE FROM owner_alert_pending WHERE subject=?", (subject,))
                continue
            level, scope, expiry = observation
            previous = db.execute("SELECT scope, level FROM owner_alert_level WHERE subject=?", (subject,)).fetchone()
            new_level, event = transition(subject, previous, scope, level)
            if previous is not None and previous != (scope, level):
                db.execute("DELETE FROM owner_alert_pending WHERE subject=?", (subject,))
            db.execute("INSERT INTO owner_alert_level VALUES (?, ?, ?) ON CONFLICT(subject) "
                       "DO UPDATE SET scope=excluded.scope, level=excluded.level", (subject, scope, new_level))
            if event is not None:
                queue(db, subject, event, now, min(expiry, now + ALERT_TTL))
    return {"ok": True}


def receive(db, request, now):
    if request["action"] == "observe" and set(request) == {"action", "at", "leases", "signals"}:
        return observe(db, request, now)
    if request == {"action": "alert-slots"}:
        slots = [slot for (slot,) in db.execute("SELECT slot FROM subscriptions WHERE expires IS NULL OR expires>? "
                                              "ORDER BY slot LIMIT ?", (now * 1000, MAX_SUBSCRIPTIONS))]
        return {"ok": True, "slots": slots}
    raise ValueError("invalid_alert_action")


def claim(db, now):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("DELETE FROM owner_alert_pending WHERE expires<=?", (now,))
        row = db.execute("SELECT q.subject, q.recipient, q.event, q.id, q.at, "
                         "MIN(q.expires, l.expires, COALESCE(s.expires / 1000, q.expires)), s.payload "
                         "FROM owner_alert_pending q JOIN subscriptions s ON s.slot=q.slot AND s.recipient=q.recipient "
                         "JOIN owner_alert_leases l ON l.slot=q.slot "
                         "WHERE l.expires>? AND s.registered<=q.at AND (s.expires IS NULL OR s.expires>?) "
                         "ORDER BY q.at, CASE q.event WHEN 'critical' THEN 0 WHEN 'near' THEN 1 ELSE 2 END, "
                         "q.subject, q.recipient LIMIT 1", (now, now * 1000)).fetchone()
        if row is None:
            return None
        subject, recipient, event, ident, at, expires, payload = row
        db.execute("DELETE FROM owner_alert_pending WHERE subject=? AND recipient=?", (subject, recipient))
        return {"type": "owner-alert", "id": ident, "subject": subject, "event": event, "at": at}, recipient, payload, expires
