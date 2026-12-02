"""Collect and roll up host-side traffic independently of provider billing."""

import datetime as dt
import json
import math
from pathlib import Path


SAMPLER = Path(__file__).with_name("traffic_sample.py")
UTC = dt.timezone.utc
PLANS = {
    "standby": {
        "label": "1 TB / 月", "limit": 1, "unit": "TB", "frequency": "monthly",
        "direction": None, "cycle": None,
        "source": "https://dedione.com/store/special-vps-plans",
    },
    "gateway": {
        "label": "1T（订单规格）", "limit": 1, "unit": "T", "frequency": None,
        "direction": None, "cycle": None,
        "source": "https://cn.raksmart.com/blog/?p=13250",
    },
}


def sample_host(run, ssh, alias):
    """Use the collector's existing pinned SSH command and subprocess wrapper."""
    return json.loads(run([*ssh, alias, "python3 -B -"], SAMPLER.read_bytes(), timeout=22))


def timestamp(value):
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("Expected a timestamp with a timezone")
    return parsed.astimezone(UTC)


def iso(epoch):
    return dt.datetime.fromtimestamp(epoch, UTC).isoformat() if epoch is not None else None


def month_window(now):
    start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    end = (start + dt.timedelta(days=32)).replace(day=1)
    return int(start.timestamp()), int(end.timestamp())


def count(value):
    return type(value) is int and value >= 0


def valid_counter(record, start, at):
    return (
        isinstance(record, dict)
        and isinstance(record.get("id"), str) and bool(record["id"])
        and isinstance(record.get("interface"), str) and bool(record["interface"])
        and all(count(record.get(key)) for key in ("at", "rxBytes", "txBytes"))
        and type(record.get("bootSeconds")) in (int, float)
        and math.isfinite(record["bootSeconds"]) and record["bootSeconds"] >= 0
        and start <= record["at"] <= at
    )


def update_counter(previous, current, start, at):
    """Keep measured deltas only between comparable samples inside this UTC month."""
    old = previous if valid_counter(previous, start, at) else None
    if not valid_counter(current, start, at):
        return old, False
    if old and current["at"] <= old["at"]:
        return old, current["at"] == old["at"] and current["id"] == old["id"]

    record = {key: current[key] for key in ("id", "interface", "at", "bootSeconds", "rxBytes", "txBytes")}
    for key in ("monthRxBytes", "monthTxBytes", "since", "through"):
        record[key] = old.get(key) if old else None
    if old and current["id"] == old["id"] and current["interface"] == old["interface"]:
        elapsed = current["at"] - old["at"]
        boot_elapsed = current["bootSeconds"] - old["bootSeconds"]
        rx = current["rxBytes"] - old["rxBytes"]
        tx = current["txBytes"] - old["txBytes"]
        # A backwards counter or inconsistent clock leaves the interval unmeasured.
        if min(rx, tx) >= 0 and boot_elapsed > 0 and abs(elapsed - boot_elapsed) <= 2:
            record["monthRxBytes"] = (record["monthRxBytes"] or 0) + rx
            record["monthTxBytes"] = (record["monthTxBytes"] or 0) + tx
            record["since"] = record["since"] if record["since"] is not None else old["at"]
            record["through"] = current["at"]
    return record, True


def matching_vnstat(sample, start, at, current):
    return (
        isinstance(sample, dict) and current is not None
        and all(count(sample.get(key)) for key in ("start", "created", "at", "rxBytes", "txBytes"))
        and sample["start"] == start < sample["at"] <= min(at, current["at"])
        and 0 < sample["created"] < sample["at"]
    )


def host_traffic(previous, sample, start, end, now):
    sample = sample or {}
    current = sample.get("counter")
    # A few seconds of wall-clock skew are acceptable within the same UTC month.
    latest = min(end - 1, now + 5)
    counter, fresh = update_counter(previous.get("counter"), current, start, latest)
    host = {
        "status": "unknown", "rxBytes": None, "txBytes": None,
        "start": iso(start), "end": iso(end), "observedSince": None, "observedThrough": None,
        "interface": counter["interface"] if counter else None, "source": None, "stale": False,
        "counter": counter,
    }
    if counter and count(counter.get("through")):
        host.update(status="observed-only", rxBytes=counter["monthRxBytes"],
                    txBytes=counter["monthTxBytes"], observedSince=iso(counter["since"]),
                    observedThrough=iso(counter["through"]), source="nic-counter",
                    stale=not fresh or counter["through"] < counter["at"])

    vnstat = sample.get("vnstat")
    if fresh and matching_vnstat(vnstat, start, latest, current):
        observed_since = max(vnstat["created"], start)
        # Keep a single source for both directions. A vnStat update can lag the NIC.
        if host["source"] is None or (
            observed_since <= counter["since"]
            and vnstat["rxBytes"] >= host["rxBytes"] and vnstat["txBytes"] >= host["txBytes"]
        ):
            host.update(status="estimated" if observed_since == start else "observed-only",
                        rxBytes=vnstat["rxBytes"], txBytes=vnstat["txBytes"],
                        observedSince=iso(observed_since), observedThrough=iso(vnstat["at"]),
                        source="vnstat", stale=now - vnstat["at"] > 1800)
    if previous.get("source") == "vnstat" and previous["start"] == host["start"] and (
        host["source"] is None or previous["rxBytes"] > host["rxBytes"]
        or previous["txBytes"] > host["txBytes"]
        or (host["source"] == "vnstat" and previous["observedThrough"] > host["observedThrough"])
    ):
        # Retain the last wider observation when vnStat temporarily stops reporting.
        host = {**previous, "counter": counter, "stale": True}
    if host["source"] is None:
        host["reason"] = "baseline_only" if counter else "sample_unavailable"
    return host


def apply(previous, incoming):
    """Apply under the publisher lock using its last accepted snapshot.

    The collector supplies `trafficSample` per host. The published `traffic.host.counter`
    carries the compact monthly state independently of the chart history's retention.
    """
    now = timestamp(incoming["updated"])
    if previous and timestamp(previous["updated"]) > now:
        return previous
    start, end = month_window(now)
    previous_hosts = {(item["account"], item["name"]): item
                      for item in (previous or {}).get("hosts", [])}
    hosts = []
    for source in incoming["hosts"]:
        host = dict(source)
        raw = host.pop("trafficSample", None)
        account = host["account"]
        key = account, host["name"]
        old = ((previous_hosts.get(key, {}).get("traffic") or {}).get("host") or {})
        plan = PLANS.get(account)
        reason = "provider_plan_unknown"
        if plan:
            reason = "provider_cycle_or_direction_unknown"
        elif account == "oci-main":
            reason = "separate_cloud_usage"
        remaining = {"status": "unknown", "bytes": None, "reason": reason}
        observed = host_traffic(old, raw, start, end, int(now.timestamp()))
        host["traffic"] = {
            "plan": plan, "remaining": remaining,
            "host": observed,
            "planLabel": plan["label"] if plan else "云出站额度见 OCI 账户",
            "limitBytes": 10**12 if plan and plan["unit"] == "TB" and plan["limit"] == 1 else None,
            "remainingBytes": None, "coverage": observed["status"],
            "rxBytes": observed["rxBytes"], "txBytes": observed["txBytes"],
            "source": "主机网卡累计观测" if observed["source"] else "等待可用网卡计数",
            "periodLabel": "观测窗口为 UTC 自然月",
            "note": ("采样覆盖 " + str(observed["observedSince"]) + " 至 " + str(observed["observedThrough"])
                     + "。重启和计数不连续的区间可能缺失。" if observed["observedSince"] else "尚无完整采样区间。")
                    + (" 服务商重置日和计费方向待核对。" if plan else " 云端计费另按出站用量归集。"),
        }
        hosts.append(host)
    return {**incoming, "hosts": hosts}
