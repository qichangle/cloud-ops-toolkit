"""Validate the subscription boundary on both hosts."""

import base64
import hashlib
import json
import re


FCM_ENDPOINT = re.compile(r"https://fcm\.googleapis\.com/fcm/send/[A-Za-z0-9_:\-]{20,512}")
BASE64URL = re.compile(r"[a-zA-Z0-9_-]+")
SLOT = re.compile(r"[a-f0-9]{64}")
EVENT_ID = re.compile(r"[a-f0-9]{32}")
FRAME_LIMIT = 2048
TEST_TTL = 120
TEST_STATES = ("queued", "attempting", "accepted", "unconfirmed", "unavailable", "expired")
ALERT_TTL = 300
ALERT_LEASE_TTL = 180
EXPIRY_SUBJECTS = frozenset(("oci-credit-expiry", "gcp-credit-expiry", "rak-due", "domain-expiry"))
COLLECTOR_SUBJECTS = frozenset(("inventory-collector", "live-collector", "resources-collector", "laptop-resources-collector"))
ALERT_SUBJECTS = EXPIRY_SUBJECTS | COLLECTOR_SUBJECTS | frozenset((
    "oci-a1-cpu", "oci-a1-memory", "oci-outbound", "oci-credit", "gcp-credit", "dedione-traffic", "rak-traffic",
))


def fcm_endpoint(value):
    return isinstance(value, str) and FCM_ENDPOINT.fullmatch(value) is not None


def key_bytes(value, size):
    if not isinstance(value, str) or len(value) != (size * 8 + 5) // 6 or not BASE64URL.fullmatch(value):
        raise ValueError("invalid_subscription_key")
    decoded = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if len(decoded) != size or base64.urlsafe_b64encode(decoded).decode("ascii").rstrip("=") != value:
        raise ValueError("invalid_subscription_key")
    return decoded


def subscription(value):
    if not isinstance(value, dict) or set(value) - {"endpoint", "keys", "expirationTime"}:
        raise ValueError("invalid_subscription")
    endpoint, keys = value.get("endpoint"), value.get("keys")
    if not fcm_endpoint(endpoint):
        raise ValueError("chrome_push_endpoint_required")
    if not isinstance(keys, dict) or set(keys) != {"auth", "p256dh"}:
        raise ValueError("invalid_subscription_keys")
    key_bytes(keys["auth"], 16)
    if key_bytes(keys["p256dh"], 65)[0] != 4:
        raise ValueError("invalid_subscription_key")
    expiry = value.get("expirationTime")
    if expiry is not None and (type(expiry) is not int or not 0 < expiry <= 253402300799000):
        raise ValueError("invalid_subscription_expiration")
    return {"endpoint": endpoint, "keys": keys, "expirationTime": expiry}


def endpoint_id(value):
    return hashlib.sha256(value.encode("ascii")).hexdigest()


def encode(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=True, allow_nan=False).encode("ascii")
