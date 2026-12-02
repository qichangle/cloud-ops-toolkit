"""Drain the DediOne owner alert queue without delaying site-health alerts."""

import json
import os
from pathlib import Path
import time

from . import alert_queue, store
from .common import ALERT_TTL, subscription
from .sender import push_fcm


def deliver(db, push, clock):
    alert_queue.initialize(db)
    stats = {"attempted": 0, "accepted": 0, "removed": 0}
    for _ in range(store.MAX_SUBSCRIPTIONS):
        item = alert_queue.claim(db, int(clock()))
        if item is None:
            break
        event, recipient, payload, expires = item
        try:
            value = subscription(json.loads(payload))
        except (TypeError, ValueError, RecursionError):
            store.remove_if_unchanged(db, recipient, payload)
            stats["removed"] += 1
            continue
        ttl = min(ALERT_TTL, expires - int(clock()))
        if ttl <= 0:
            continue
        stats["attempted"] += 1
        status = push(value, event, ttl)
        if status in (404, 410):
            store.remove_if_unchanged(db, recipient, payload)
            stats["removed"] += 1
        elif 200 <= status < 300:
            stats["accepted"] += 1
    return stats


def main():
    private_key = Path(os.environ["CREDENTIALS_DIRECTORY"]) / "vapid"

    def push(value, event, ttl):
        return push_fcm(value, event, private_key, ttl=ttl, urgency="normal")

    with store.database() as db:
        stats = deliver(db, push, time.time)
    if stats["attempted"]:
        print("Owner Web Push " + " ".join(f"{key}={value}" for key, value in stats.items()))


if __name__ == "__main__":
    main()
