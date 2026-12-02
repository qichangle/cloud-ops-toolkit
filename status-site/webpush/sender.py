"""Translate the local DediOne A1 health transition into one FCM Web Push attempt."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import time

from . import store
from .common import TEST_TTL, encode, fcm_endpoint, subscription


ORIGIN = os.environ.get("CLOUDOPS_PANEL_ORIGIN", "https://panel.example.invalid")
MAX_SAMPLE_AGE = 360
DELIVERY_TTL = 600


def _timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.utcoffset() is None:
        raise ValueError("time_zone_required")
    return stamp.timestamp()


def health_event(data, now):
    try:
        if data["version"] != 1 or data["target"]["hostname"] != urlsplit(ORIGIN).hostname or data["target"]["path"] != "/":
            return None
        checked = _timestamp(data["checked_at"])
        if not -15 <= now - checked <= MAX_SAMPLE_AGE:
            return None
        transition = data["last_transition"]
        kind = transition["kind"]
        at = _timestamp(transition["at"])
        if not 0 <= checked - at or not -15 <= now - at < DELIVERY_TTL:
            return None
        if kind == "failure":
            if data["state"] != "down" or not data["consecutive_failures"] >= 3 or data["sample_ok"] is not False:
                return None
        elif kind == "recovery":
            if data["state"] != "up" or data["sample_ok"] is not True or data["http_status"] != 401:
                return None
        else:
            return None
        identity = hashlib.sha256(f"a1-site-health:{kind}:{at}".encode("ascii")).hexdigest()[:32]
        return {"type": "a1-site-health", "id": identity, "event": kind, "at": int(at)}
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        return None


def deliver(db, event, push, now):
    counts = {"attempted": 0, "accepted": 0, "removed": 0, "unconfirmed": 0}
    recipients = store.candidates(db, now, event["at"] if event else 0)
    if event is None:
        return counts
    for recipient in recipients:
        payload = store.claim_attempt(db, recipient, event["id"], now)
        if payload is None:
            continue
        counts["attempted"] += 1
        try:
            value = subscription(json.loads(payload))
        except (TypeError, ValueError, RecursionError):
            store.remove_if_unchanged(db, recipient, payload)
            counts["removed"] += 1
            continue
        status = push(value, event)
        if status in (404, 410):
            store.remove_if_unchanged(db, recipient, payload)
            counts["removed"] += 1
        elif 200 <= status < 300:
            counts["accepted"] += 1
        else:
            counts["unconfirmed"] += 1
    return counts


def deliver_test(db, push, clock):
    item = store.claim_test(db, int(clock()))
    if item is None:
        return
    event, recipient, payload = item
    state = "unavailable"
    try:
        value = subscription(json.loads(payload))
    except (TypeError, ValueError, RecursionError):
        store.remove_if_unchanged(db, recipient, payload)
    else:
        status = push(value, event)
        if status in (404, 410):
            store.remove_if_unchanged(db, recipient, payload)
        state = "accepted" if 200 <= status < 300 else "unconfirmed"
    store.finish_test(db, event["id"], state, int(clock()))


def push_fcm(value, event, private_key, *, ttl=DELIVERY_TTL, urgency="high"):
    import requests
    from pywebpush import webpush, WebPushException

    class FcmSession(requests.Session):
        def request(self, method, url, **kwargs):
            if method.upper() != "POST" or not fcm_endpoint(url):
                raise ValueError("disallowed_push_destination")
            kwargs["allow_redirects"] = False
            kwargs["verify"] = True
            return super().request(method, url, **kwargs)

    try:
        is_test = event["type"] == "device-push-test"
        if is_test:
            ttl = min(TEST_TTL, event["at"] + TEST_TTL - int(time.time()))
        if ttl <= 0:
            return 0
        with FcmSession() as session:
            session.trust_env = False
            response = webpush(
                subscription_info=value, data=encode(event).decode("ascii"),
                vapid_private_key=str(private_key), vapid_claims={"sub": ORIGIN},
                headers={"Topic": event["id"], "Urgency": urgency},
                ttl=ttl, timeout=6, requests_session=session,
            )
            return response.status_code
    except WebPushException as error:
        return error.response.status_code if error.response is not None else 0
    except (requests.RequestException, OSError, TypeError, ValueError):
        return 0


def main():
    credentials = Path(os.environ["CREDENTIALS_DIRECTORY"])
    now = int(time.time())
    event = None
    try:
        event = health_event(json.loads((credentials / "health").read_text(encoding="utf-8")), now)
    except (OSError, ValueError, RecursionError):
        pass
    with store.database() as db:
        def push(value, current):
            return push_fcm(value, current, credentials / "vapid")

        counts = deliver(db, event, push, now)
        deliver_test(db, push, time.time)
    if counts["attempted"]:
        stats = " ".join(f"{key}={value}" for key, value in counts.items())
        print(f"A1 site {event['event']} Web Push {stats}")


if __name__ == "__main__":
    main()
