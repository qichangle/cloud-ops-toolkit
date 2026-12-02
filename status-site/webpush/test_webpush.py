"""Offline regression checks. Every notification is captured by a fake sender."""

from base64 import urlsafe_b64encode
from datetime import datetime, timezone
import sqlite3
from unittest import TestCase, main
from unittest.mock import patch

from . import alert_queue, alert_sender, control, observe, receiver, sender, store
from .common import ALERT_SUBJECTS, COLLECTOR_SUBJECTS, FRAME_LIMIT, encode


NOW = 1796130000
SLOTS = [control._slot(bytes([index]) * 32) for index in range(8)]


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


def subscription(index, expires=None):
    def b64(value):
        return urlsafe_b64encode(value).decode("ascii").rstrip("=")

    return {
        "endpoint": "https://fcm.googleapis.com/fcm/send/" + str(index) * 24,
        "keys": {"auth": b64(bytes(16)), "p256dh": b64(b"\x04" + bytes(64))},
        "expirationTime": expires,
    }


class WebPushTests(TestCase):
    def setUp(self):
        context = store.database(":memory:")
        self.db = context.__enter__()
        self.addCleanup(context.__exit__, None, None, None)
        self.now = NOW
        self.pushes = []

    def receive(self, action, index, **fields):
        return receiver.receive(self.db, {"action": action, "slot": SLOTS[index], **fields}, self.now)

    def enroll(self, index, *, destination=None, expires=None):
        self.receive("subscribe", index, subscription=subscription(index if destination is None else destination, expires))

    def push(self, value, event, ttl=None):
        self.pushes.append((value, event, ttl))
        return 201

    def watch(self, signals, leases=None):
        command = {"action": "observe", "at": self.now, "signals": signals,
                   "leases": {SLOTS[0]: self.now + 180} if leases is None else leases}
        return receiver.receive(self.db, command, self.now)

    def drain(self):
        alert_sender.deliver(self.db, self.push, lambda: self.now)

    def test_only_targeted_test_and_safe_receipt(self):
        self.assertEqual(self.receive("test", 0)["error"], "push_subscription_required")
        self.enroll(0)
        self.enroll(1)
        with patch.object(control, "_sync", side_effect=lambda action, slot, _: self.receive(action, SLOTS.index(slot))):
            status, result = control.change(bytes(32), {"action": "test"})
            self.assertEqual(status, 202)
            event = result["test"]
            self.assertEqual(event["state"], "queued")
            self.assertEqual(control.change(bytes(32), {"action": "test"})[1]["retryAfter"], 300)
            self.assertEqual(control.change(bytes(32), {"action": "test", "slot": SLOTS[1]})[0], 400)
        self.enroll(0)
        sender.deliver_test(self.db, self.push, lambda: self.now)
        sender.deliver_test(self.db, self.push, lambda: self.now)
        self.assertEqual(self.pushes, [(subscription(0), {"type": "device-push-test", "id": event["id"],
                                                          "event": "test", "at": self.now}, None)])
        self.assertEqual(self.receive("status", 0)["test"]["state"], "accepted")
        self.assertIsNone(self.receive("status", 1)["test"])

    def test_test_rate_expiry_and_endpoint_transfer(self):
        for index in range(4):
            self.enroll(index)
        self.receive("test", 0)
        self.enroll(1, destination=0)
        self.assertEqual(self.receive("test", 1)["retryAfter"], 300)
        self.assertEqual(self.receive("status", 0)["test"]["state"], "unavailable")
        self.receive("test", 2)
        self.receive("test", 3)
        self.enroll(4)
        self.assertEqual(self.receive("test", 4)["retryAfter"], 600)
        self.now += 120
        sender.deliver_test(self.db, self.push, lambda: self.now)
        self.assertEqual(self.pushes, [])
        self.assertEqual(self.receive("status", 2)["test"]["state"], "expired")

    def test_stopped_sender_does_not_retry_claim(self):
        self.enroll(0)
        self.receive("test", 0)
        self.assertIsNotNone(store.claim_test(self.db, self.now))
        self.now += 71
        self.assertIsNone(store.claim_test(self.db, self.now))
        self.assertEqual(self.receive("status", 0)["test"]["state"], "unconfirmed")

    def test_health_uses_existing_subscription_without_alert_lease(self):
        self.enroll(0)
        self.now += 3
        event = sender.health_event({"version": 1, "target": {"hostname": "panel.example.invalid", "path": "/"},
                                     "checked_at": iso(self.now), "last_transition": {"at": iso(self.now), "kind": "failure"},
                                     "state": "down", "consecutive_failures": 3, "sample_ok": False}, self.now)
        self.assertIsNotNone(event)
        self.assertEqual(sender.deliver(self.db, event, self.push, self.now)["accepted"], 1)
        self.assertEqual(sender.deliver(self.db, event, self.push, self.now)["attempted"], 0)

    def test_unknown_dedupes_and_later_fresh_recovery(self):
        self.enroll(0)
        self.enroll(1)
        self.watch({"oci-outbound": ["near", 1, self.now + 300]})
        self.drain()
        self.now += 60
        self.watch({"oci-outbound": ["near", 1, self.now + 300]})
        self.drain()
        self.now += 60
        self.watch({})
        self.drain()
        self.assertEqual([event["event"] for _, event, _ in self.pushes], ["near"])
        self.now += 60
        self.watch({"oci-outbound": ["normal", 1, self.now + 300]})
        self.drain()
        self.assertEqual([event["event"] for _, event, _ in self.pushes], ["near", "recovery"])
        self.assertTrue(all(value == subscription(0) and ttl <= 180 for value, _, ttl in self.pushes))

    def test_expired_lease_and_observation_are_not_sent(self):
        self.enroll(0)
        start = self.now
        self.watch({"live-collector": ["critical", 0, start + 300]}, {SLOTS[0]: start + 2})
        self.now += 2
        self.drain()
        self.now += 1
        self.watch({"live-collector": ["normal", 0, self.now + 1]})
        self.now += 1
        self.drain()
        self.assertEqual(self.pushes, [])

    def test_fresh_and_typed_allowlisted_snapshot_projection(self):
        snap = {"updated": iso(self.now), "accounts": [
            {"id": "standby", "reportedTraffic": {"used": 1000, "total": 1000}},
            {"id": "gateway", "providerData": {"status": "matched", "checkedAt": iso(self.now),
              "matchedIp": "fixture", "instance": {"nextDueDate": iso(self.now + 3 * observe.DAY)[:10]},
              "traffic": {"status": "verified", "asOf": iso(self.now), "direction": "bidirectional",
                          "periodStart": iso(self.now - 100), "periodEnd": iso(self.now + 100),
                          "remainingBytes": 15, "limitBytes": 100}}},
            {"id": "oci-main", "type": "oci", "cloud": {"allowance": {"metrics": [{"unit": "GB", "limit": 10000,
                "state": "verified", "source": "OCI Usage API", "observed": 8100, "projected": 50000,
                "latest_bucket_end": iso(self.now + 60)}]}}},
            {"id": "gcp-main", "type": "gcp", "reportedGrantBalance": {"amount": 0, "expires": iso(self.now)}},
        ], "hosts": [{"account": "gateway", "providerIp": "fixture"}]}
        resources = {"updated": iso(self.now), "hosts": {"local": {"at": iso(self.now - observe.RESOURCES_AGE)}}}
        current = observe.extract(snap, {}, resources, self.now)
        self.assertEqual({name: row[0] for name, row in current.items()}, {"inventory-collector": "normal",
                         "resources-collector": "critical", "oci-outbound": "near", "rak-due": "near", "rak-traffic": "near"})
        self.assertEqual(observe.extract(snap, {}, {}, self.now + observe.SNAPSHOT_AGE),
                         {"inventory-collector": ["critical", 0, self.now + observe.SNAPSHOT_AGE + 300]})

    def test_frame_bound_and_only_active_phone_leases(self):
        signals = {subject: ["critical", 0 if subject in COLLECTOR_SUBJECTS else self.now, self.now + 300]
                   for subject in ALERT_SUBJECTS}
        frame = {"action": "observe", "at": self.now, "signals": signals,
                 "leases": {slot: self.now + 180 for slot in SLOTS}}
        self.assertLessEqual(len(encode(frame)), FRAME_LIMIT)
        self.assertEqual(alert_queue.validate(frame, self.now)[2], signals)
        with sqlite3.connect(":memory:") as sessions:
            sessions.executescript("CREATE TABLE grants(hash, kind, expires); CREATE TABLE phones(session);")
            for index, kind, expiry in ((0, "phone", 900), (1, "session", 900), (2, "phone", 0), (3, "phone", 7)):
                signature = bytes([index]) * 32
                sessions.execute("INSERT INTO grants VALUES (?, ?, ?)", (signature, kind, self.now + expiry))
                sessions.execute("INSERT INTO phones VALUES (?)", (signature,))
            self.assertEqual(observe.phone_leases(sessions, SLOTS, self.now),
                             {SLOTS[0]: self.now + 180, SLOTS[3]: self.now + 7})


if __name__ == "__main__":
    main()
