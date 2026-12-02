"""Atomically publish an owner snapshot on Linux and retain seven days of real samples."""
import datetime as dt
import fcntl
import json
import os
import sys
import tempfile
from pathlib import Path
import traffic
from oci_cost import merge_windows_cost

if __name__ == "__main__":
    sys.path.append("/usr/local/lib/cloudops-device")
import traffic_records


def timestamp(value):
    observed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if observed.tzinfo is None:
        raise ValueError("A timezone is required for observations")
    return observed.astimezone(dt.timezone.utc)


def observation(snapshot):
    egress = snapshot.get("egress") or {}
    hosts = []
    for host in snapshot["hosts"]:
        if "sample" not in host and "clashDelay" not in host:
            continue
        sample = host.get("sample") or {}
        metrics = {key: sample.get(key) for key in
                   ("cpuPercent", "memoryPercent", "diskPercent", "rxMbps", "txMbps")}
        if "gpus" in sample:
            metrics["gpus"] = sample["gpus"]
        if "clashDelay" in host:
            metrics["clashDelay"] = host["clashDelay"]
        hosts.append({"account": host["account"], "name": host["name"], **metrics})
    finance = []
    for account in snapshot.get("accounts", []):
        view = (account.get("cloud") or {}).get("allowance") or {}
        provider = account.get("providerData") or {}
        if account.get("type") in ("oci", "gcp"):
            balance = view.get("balance") or {}
            kind, as_of = "credit", balance.get("asOf")
        elif provider.get("status") == "matched" and not provider.get("historical"):
            balance = provider.get("balance") or {}
            kind, as_of = "account", provider.get("checkedAt")
        else:
            continue
        if (not balance.get("historical") and balance.get("amount") is not None
                and balance.get("currency") and as_of):
            finance.append({"account":account["id"], "kind":kind, "currency":balance["currency"],
                            "amount":balance["amount"], "asOf":as_of})
    return {"at": snapshot["updated"], "egressMs": egress.get("milliseconds"),
            "egressMatch": egress.get("matches"), "hosts": hosts, "finance":finance}


def merged(previous, incoming):
    newest = traffic.apply(previous, incoming)
    points = []
    if previous:
        points.extend(previous.get("history", []))
        points.append(observation(previous))
        old_accounts = {a["id"]:a for a in previous["accounts"]}
        if newest is not previous:
            for account in newest.get("accounts", []):
                if account["id"] == "gateway":
                    current = account.get("providerData") or {}
                    prior = old_accounts.get(account["id"], {}).get("providerData") or {}
                    if (current.get("status") in (None, "unavailable") and prior.get("status") == "matched"
                            and prior.get("matchedIp") and prior.get("checkedAt")):
                        account["providerData"] = {**prior, "historical":True, "lastAttemptAt":incoming["updated"],
                            "note":"本轮读取失败，保留上次按 IP 匹配的服务商观测。"}
                    elif (current.get("status") == "matched" and current.get("matchedIp")
                          and current["matchedIp"] == prior.get("matchedIp")
                          and not current.get("balance") and prior.get("balance")):
                        current["balance"] = {**prior["balance"], "historical":True,
                                              "asOf":prior["balance"].get("asOf") or prior.get("checkedAt")}
                if account.get("type") != "oci":
                    continue
                old_costs = old_accounts.get(account["id"], {}).get("cloud") or {}
                old_credit = (old_costs.get("allowance") or {}).get("balance") or {}
                cloud = account.get("cloud") or {}
                view = cloud.get("allowance") or {}
                if (view.get("balance") or {}).get("amount") is None and old_credit.get("amount") is not None:
                    view["balance"] = {**old_credit, "label":"上次查到的促销金余额", "historical":True}
                    view.setdefault("notes", []).append("本次未取得余额，以上次成功核对时间为准。")
                    cloud["allowance"] = view
                    account["cloud"] = cloud
    points.append(observation(incoming))
    incoming_accounts = {account["id"]: account for account in incoming.get("accounts", [])}
    prior_snapshot = previous or {}
    prior_accounts = {account["id"]: account for account in prior_snapshot.get("accounts", [])}
    for account in newest.get("accounts", []):
        if account.get("type") != "oci":
            continue
        prior_cloud = prior_accounts.get(account["id"], {}).get("cloud") or {}
        incoming_cloud = incoming_accounts.get(account["id"], {}).get("cloud") or {}
        cost = merge_windows_cost(prior_cloud, incoming_cloud, prior_snapshot.get("updated"),
                                  incoming["updated"] if account["id"] in incoming_accounts else None)
        if cost:
            account["cloud"] = {**(account.get("cloud") or {}), **cost}
    end = timestamp(newest["updated"])
    start = end - dt.timedelta(days=7)
    by_time = {}
    for point in points:
        observed = timestamp(point["at"])
        if start <= observed <= end:
            by_time[observed] = point
    result = {**newest, "history": [by_time[t] for t in sorted(by_time)]}
    traffic_records.merge_reports(result, previous)
    return result


def publish(incoming, directory):
    # A lock on this directory survives snapshot.json being atomically replaced.
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        path = directory / "snapshot.json"
        previous = json.loads(path.read_bytes()) if path.exists() else None
        data = merged(previous, incoming)
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as stream:
            temporary = Path(stream.name)
            try:
                stream.write(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8"))
                stream.flush()
                os.fchown(stream.fileno(), -1, os.fstat(fd).st_gid)
                os.fchmod(stream.fileno(), 0o640)
                os.fsync(stream.fileno())
                os.replace(temporary, path)
                os.fsync(fd)
            finally:
                temporary.unlink(missing_ok=True)
    finally:
        os.close(fd)


if __name__ == "__main__":
    publish(json.load(sys.stdin.buffer), Path("/srv/cloudops-owner"))
