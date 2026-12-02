"""A1 hooks for the already-paired, same-origin device handler."""

import hashlib
import json
import os
from pathlib import Path
import subprocess

from .common import EVENT_ID, FRAME_LIMIT, TEST_STATES, encode, key_bytes, subscription


CONFIG = Path("/var/lib/cloudops-device/webpush-sync")
TARGET = os.environ.get("CLOUDOPS_PUSH_TARGET", "cloudops-push-sync@push.example.invalid")


def _slot(signature):
    if not isinstance(signature, bytes) or len(signature) != 32:
        raise ValueError("paired_session_required")
    return hashlib.sha256(b"cloudops-webpush-slot-v1\x00" + signature).hexdigest()


def _sync(action, slot, value=None):
    frame = {"action": action, "slot": slot}
    if value is not None:
        frame["subscription"] = value
    return _exchange(frame)


def _exchange(frame):
    data = encode(frame)
    if len(data) > FRAME_LIMIT:
        raise ValueError("sync_frame_too_large")
    output = subprocess.run([
        "/usr/bin/ssh", "-F", "/dev/null", "-T", "-oBatchMode=yes", "-oConnectTimeout=3",
        "-oStrictHostKeyChecking=yes", "-oIdentitiesOnly=yes", "-oIdentityAgent=none",
        "-oGlobalKnownHostsFile=/dev/null", "-oHostKeyAlias=203.0.113.30",
        f"-oUserKnownHostsFile={CONFIG / 'known_hosts'}", "-i", str(CONFIG / "id_ed25519"), TARGET,
    ], input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=6).stdout
    if not 0 < len(output) <= FRAME_LIMIT:
        raise OSError("invalid_sync_reply")
    reply = json.loads(output)
    if not isinstance(reply, dict):
        raise OSError("subscription_sync_rejected")
    return reply


def _enabled(reply):
    if reply.get("ok") is not True or type(reply.get("enabled")) is not bool:
        raise OSError("subscription_sync_rejected")
    return reply["enabled"]


def _test_result(value):
    if not isinstance(value, dict) or set(value) != {"id", "state", "at"}:
        raise OSError("invalid_test_reply")
    ident, state, at = value["id"], value["state"], value["at"]
    if (not isinstance(ident, str) or not EVENT_ID.fullmatch(ident) or state not in TEST_STATES
            or type(at) is not int or not 0 < at <= 253402300799):
        raise OSError("invalid_test_reply")
    return {"id": ident, "state": state, "at": at}


def status(signature):
    try:
        slot = _slot(signature)
    except ValueError:
        return 403, {"ok": False, "error": "paired_session_required"}
    try:
        key = (CONFIG / "vapid-public").read_text(encoding="ascii").strip()
        if key_bytes(key, 65)[0] != 4:
            raise ValueError("invalid_public_key")
        remote = _sync("status", slot)
        result = {"ok": True, "publicKey": key, "enabled": _enabled(remote)}
        if "test" in remote:
            result["test"] = _test_result(remote["test"]) if remote["test"] is not None else None
        return result
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return 503, {"ok": False, "error": "subscription_sync_unavailable"}


def change(signature, payload):
    try:
        slot = _slot(signature)
    except ValueError:
        return 403, {"ok": False, "error": "paired_session_required"}
    if not isinstance(payload, dict):
        return 400, {"ok": False, "error": "invalid_subscription_request"}
    action = payload.get("action")
    value = None
    if action == "subscribe" and set(payload) == {"action", "subscription"}:
        try:
            value = subscription(payload["subscription"])
        except ValueError as error:
            return 400, {"ok": False, "error": str(error)}
    elif action not in ("unsubscribe", "test") or set(payload) != {"action"}:
        return 400, {"ok": False, "error": "invalid_subscription_request"}
    try:
        remote = _sync(action, slot, value)
        if action == "test":
            if remote.get("ok") is False:
                error = remote.get("error")
                if error == "push_subscription_required":
                    return 409, {"ok": False, "error": error}
                retry = remote.get("retryAfter")
                if error == "push_test_rate_limited" and type(retry) is int and 0 < retry <= 600:
                    return 429, {"ok": False, "error": error, "retryAfter": retry}
            test = _test_result(remote.get("test"))
            if _enabled(remote) is not True or test["state"] != "queued":
                raise OSError("invalid_test_reply")
            return 202, {"ok": True, "enabled": True, "test": test}
        enabled = _enabled(remote)
        if enabled != (action == "subscribe"):
            raise OSError("subscription_sync_unconfirmed")
        return 200, {"ok": True, "enabled": enabled}
    except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
        return 503, {"ok": False, "error": "subscription_sync_unavailable"}


def revoke(signature):
    """Remove a subscription when the paired device is explicitly revoked."""
    return change(signature, {"action": "unsubscribe"})
