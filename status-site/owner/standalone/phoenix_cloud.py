"""Publish a private projection from the independent A1 cloud collectors."""

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import tempfile


INPUTS = {
    "gcp": Path("/var/lib/cloudops-google-snapshot/google.json"),
    "colab": Path("/var/lib/cloudops-colab-snapshot/colab.json"),
}
FRESH_SECONDS = 180
FUTURE_SECONDS = 30
LIMIT = 256 * 1024
RESOURCE = re.compile(r"[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?")
VM_ID = re.compile(r"[1-9][0-9]{0,19}")
VM_STATE = re.compile(r"[A-Z_]{2,24}")
GPUS = {"T4", "L4", "A100", "G4", "H100"}
TPUS = {"V5E1", "V6E1"}


def _instant(value):
    try:
        when = datetime.fromisoformat(value)
        if when.tzinfo is not None:
            return when.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    return None


def _stamp(value):
    return value.isoformat(timespec="seconds") if value is not None else None


def _read(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(LIMIT + 1)
        if len(raw) <= LIMIT:
            value = json.loads(raw)
            if isinstance(value, dict) and type(value.get("schemaVersion")) is int and value["schemaVersion"] == 1:
                return value
    except (OSError, ValueError, RecursionError):
        pass
    return {}


def _number(value, *, nonnegative=False):
    return (type(value) in (int, float) and abs(value) < 1e100 and math.isfinite(value)
            and (not nonnegative or value >= 0))


def _vms(rows):
    if not isinstance(rows, list):
        return None
    output, identities, locations = [], set(), set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        vm_id, name, state, spec, zone = (row.get(key) for key in ("id", "name", "state", "spec", "location"))
        if (not all(type(value) is str for value in (vm_id, name, state, spec, zone))
                or not VM_ID.fullmatch(vm_id) or int(vm_id) >= 2**64 or not VM_STATE.fullmatch(state)
                or not all(RESOURCE.fullmatch(item) for item in (name, spec, zone))
                or vm_id in identities or (name, zone) in locations):
            return None
        identities.add(vm_id)
        locations.add((name, zone))
        output.append({"id": vm_id, "name": name, "state": state, "spec": spec, "location": zone})
    return output


def _google(sample):
    raw = sample.get("inventory")
    if not isinstance(raw, dict):
        return None
    storage = raw.get("storage")
    if (isinstance(storage, dict)
            and all(type(storage.get(key)) is int and 0 <= storage[key] < 2**53 for key in ("count", "gib"))):
        storage = {"count": storage["count"], "gib": storage["gib"], "scope": "项目内全部可用区及区域 · 持久磁盘"}
    else:
        storage = None
    enabled = raw.get("billingEnabled")
    allowance = sample.get("allowance")
    billing = allowance.get("billing") if isinstance(allowance, dict) else None
    metadata = {}
    if isinstance(billing, dict):
        if type(billing.get("accountOpen")) is bool:
            metadata["accountOpen"] = billing["accountOpen"]
        if isinstance(billing.get("currency"), str) and re.fullmatch("[A-Z]{3}", billing["currency"]):
            metadata["currency"] = billing["currency"]
    return {"vms": _vms(raw.get("vms")), "storage": storage,
            "billingEnabled": enabled if type(enabled) is bool else None, "billing": metadata or None}


def _listed(values, models):
    if isinstance(values, list) and all(type(item) is str and item in models for item in values):
        return values
    return None


def _colab(raw, as_of):
    balance, rate, active = (raw.get(field) for field in ("balance", "rate", "active"))
    devices = _listed(raw.get("devices"), GPUS | TPUS | {"CPU", "UNKNOWN"})
    if (not _number(balance) or not _number(rate, nonnegative=True) or type(active) is not int
            or devices is None or active != len(devices)):
        return None
    return {"at": _stamp(as_of), "status": "ok", "balance": balance, "rate": rate, "active": active,
            "devices": devices, "eligibleGpus": _listed(raw.get("eligibleGpus"), GPUS),
            "eligibleTpus": _listed(raw.get("eligibleTpus"), TPUS)}


def _source(provider, sample, now):
    field = "cloud" if provider == "gcp" else "metrics"
    status = sample.get("status")
    as_of = _instant(sample.get("updatedAt"))
    last = _instant(sample.get("lastSuccessAt"))
    if last is not None and (last - now).total_seconds() > FUTURE_SECONDS:
        last = None
    payload = None
    if as_of is None or (as_of - now).total_seconds() > FUTURE_SECONDS:
        status, as_of = "unavailable", None
    elif (now - as_of).total_seconds() > FRESH_SECONDS:
        status = "stale"
    elif provider == "gcp" and status in ("ok", "partial"):
        payload = _google(sample)
        if not payload or all(value is None for value in payload.values()):
            status, payload = "unavailable", None
        elif any(payload[key] is None for key in ("vms", "storage", "billingEnabled")):
            status = "partial"
    elif provider == "colab" and status == "ok":
        metrics = sample.get("metrics")
        observed = _instant(metrics.get("at")) if isinstance(metrics, dict) else None
        if observed is None or (observed - now).total_seconds() > FUTURE_SECONDS:
            status, as_of = "unavailable", None
        elif (now - observed).total_seconds() > FRESH_SECONDS:
            status, as_of = "stale", observed
        elif metrics.get("status") == "ok":
            as_of = observed
            payload = _colab(metrics, observed)
        if status == "ok" and payload is None:
            status = "unavailable"
    elif status not in ("authorization-required", "unavailable"):
        status = "unavailable"
    return {"status": status, "asOf": _stamp(as_of), "lastSuccessAt": _stamp(last), field: payload}


def project(paths=INPUTS, now=None):
    now = now or datetime.now(timezone.utc)
    return {"schemaVersion": 1,
            **{provider: _source(provider, _read(path), now) for provider, path in paths.items()}}


def publish():
    directory = Path(os.environ["STATE_DIRECTORY"])
    stage = None
    try:
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            stage = Path(stream.name)
            os.fchmod(stream.fileno(), 0o640)
            stream.write(json.dumps(project(), ensure_ascii=True, allow_nan=False).encode("ascii") + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        stage.replace(directory / "phoenix-cloud.json")
    finally:
        if stage is not None:
            stage.unlink(missing_ok=True)


if __name__ == "__main__":
    publish()
