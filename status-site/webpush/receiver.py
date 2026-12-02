"""Accept only the bounded subscription commands from A1's forced SSH identity."""

import json
import os
import sqlite3
import sys
import time

from . import store
from .common import FRAME_LIMIT, SLOT, encode, subscription


def receive(db, request, now):
    if not isinstance(request, dict):
        raise ValueError("invalid_sync_request")
    action, slot = request.get("action"), request.get("slot")
    if action in ("alert-slots", "observe"):
        from . import alert_queue
        return alert_queue.receive(db, request, now)
    if not isinstance(slot, str) or not SLOT.fullmatch(slot):
        raise ValueError("invalid_sync_slot")
    if action == "subscribe" and set(request) == {"action", "slot", "subscription"}:
        store.register(db, slot, subscription(request["subscription"]), now)
        return {"ok": True, "enabled": True}
    if action == "unsubscribe" and set(request) == {"action", "slot"}:
        store.revoke(db, slot)
        return {"ok": True, "enabled": False}
    if action == "status" and set(request) == {"action", "slot"}:
        return {"ok": True, "enabled": store.enabled(db, slot, now), "test": store.test_status(db, slot, now)}
    if action == "test" and set(request) == {"action", "slot"}:
        return store.queue_test(db, slot, now)
    raise ValueError("invalid_sync_request")


def main():
    os.umask(0o007)
    try:
        if os.environ.get("SSH_ORIGINAL_COMMAND"):
            raise ValueError("unexpected_ssh_command")
        frame = sys.stdin.buffer.read(FRAME_LIMIT + 1)
        if len(frame) > FRAME_LIMIT:
            raise ValueError("invalid_sync_frame")
        with store.database() as db:
            result = receive(db, json.loads(frame), int(time.time()))
    except (ValueError, RecursionError, OSError, sqlite3.Error):
        result = {"ok": False}
    sys.stdout.buffer.write(encode(result) + b"\n")


if __name__ == "__main__":
    main()
