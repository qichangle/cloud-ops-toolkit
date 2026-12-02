"""Shape source-labelled cloud observations for the owner dashboard."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import subprocess

from cloud_inventory import cloud, OCI_PYTHON

HERE = Path(__file__).resolve().parent
OCI_METRICS = {
    "a1_ocpu_hours": "A1 计算时数",
    "a1_gib_hours": "A1 内存时数",
    "block_volume_gb": "启动卷与块卷",
    "outbound_gb": "Zone 1 公网出站",
}


def oci_view(raw):
    credit, plan, notes = raw["credits"], raw["subscription"], raw["notes"]
    if not isinstance(plan, dict) or not isinstance(notes, list) or not isinstance(raw["metrics"], dict):
        raise ValueError("Invalid OCI allowance report")
    metrics = []
    for key, title in OCI_METRICS.items():
        if key not in raw["metrics"]:
            continue
        item = raw["metrics"][key]
        scope = item["scope"]
        if item.get("limit_basis") == "paid_tenancy":
            scope += "。按本租户的付费档免费额度预警。"
        elif item.get("paid_reference_limit"):
            scope += f"。按通用免费口径预警；若确认付费租户，另可对照 {item['paid_reference_limit']:,} {item['unit']}。"
        if item["state"] == "partial":
            scope += "（覆盖不完整，当前值仅供参考）"
        metrics.append({**item, "label": title, "scope": scope,
                        "state": "verified" if item["state"] in ("metered","observed") else "unknown"})
    view = {"plan": plan, "metrics": metrics, "notes": notes,
            "links": [{"label": "免费额度细则", "url": raw["sources"]["always_free"]},
                      {"label": "付费租户价目表", "url": raw["sources"]["price_list"]}]}
    if credit is not None:
        view["balance"] = {"label": "促销金可用余额", "amount": credit["remaining"],
                           "total": credit.get("total"), "currency": credit["currency"],
                           "expires": credit["expires_at"], "source": credit["source"],
                           "asOf": raw["observed_at"] if credit["remaining"] is not None else None}
    return view


def google_view(raw):
    credit = raw["trialCredit"]
    estimate = raw["computeEstimate"]
    notes = [raw[key]["detail"] for key in ("actualSpend", "budget", "billingExport", "monitoring")
             if raw[key].get("detail")]
    if estimate["value"] is not None:
        notes.insert(0, f"当前 VM 与持久磁盘估算 {estimate.get('currency') or 'USD'} {estimate['value']} / 小时。"
                     + estimate["detail"])
    if raw["billingExport"].get("visibleDatasets") == 0:
        notes.append("当前项目可见的 BigQuery 数据集为 0，未发现可见的标准结算导出表。")
    return {"balance": {"label":"欢迎金可用余额", "amount":credit["value"], "currency":credit.get("currency"),
                        "expires":raw["trialExpires"]["value"], "source":credit["source"], "asOf":credit["asOf"]},
            "computeEstimate": estimate, "actualSpend": raw["actualSpend"], "budget": raw["budget"],
            "billingExport": raw["billingExport"], "metrics":[], "notes":notes,
            "links":[{"label":title,"url":raw[key]["url"]} for key,title in
                     (("trialCredit","查看赠金"),("actualSpend","费用报表"),("budget","预算告警"))]}


def read_oci_report(args, timeout, label):
    try:
        proc = subprocess.run(args, capture_output=True, timeout=timeout, check=True,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return oci_view(json.loads(proc.stdout))
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError) as exc:
        return {"notes": [label + "：" + report_failure(exc) + "。"]}


def report_failure(exc):
    if isinstance(exc, subprocess.TimeoutExpired):
        return f"读取超过 {exc.timeout} 秒"
    if isinstance(exc, subprocess.CalledProcessError):
        return "采集进程返回错误"
    if isinstance(exc, OSError):
        return "采集进程启动失败"
    return "返回数据格式异常"


def oci_financial_cloud(account):
    args = [OCI_PYTHON, "-B", str(HERE / "oci_allowance.py"), account["profile"], account["region"]]
    evidence = account.get("consolePlan") or {}
    metrics_args = [*args, "--metrics-only"]
    if evidence.get("value") in {"PAYG", "FREE_TIER"}:
        metrics_args += ["--console-plan", evidence["value"]]
    # Run all three bounded processes together so a slow non-credit query cannot discard a good credit result.
    with ThreadPoolExecutor(max_workers=2) as pool:
        credit_job = pool.submit(read_oci_report, [*args, "--credit-only"], 70, "Oracle OneSubscription 赠金查询")
        metrics_job = pool.submit(read_oci_report, metrics_args, 60, "OCI 用量与额度采集")
        try:
            result = cloud(account)
            if not isinstance(result, dict):
                raise ValueError("Invalid OCI inventory report")
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            result = {"vms": None, "storage": None, "monthCost": None}
        credit = credit_job.result()
        metrics = metrics_job.result()
    view = {**credit, **metrics, "plan": {**credit.get("plan", {}), **metrics.get("plan", {})},
            "notes": [*credit["notes"], *metrics["notes"]]}
    if view["plan"].get("planSource") == "Oracle 控制台 Plan Type（用户核对）":
        view["plan"]["consoleChecked"] = evidence.get("checked")
    return {**result, "allowance": view}


def financial_cloud(account):
    if account["type"] == "oci":
        return oci_financial_cloud(account)
    result = cloud(account)
    try:
        from gcp_allowance import allowance
        result["billing"] = result.get("billingEnabled")
        result["allowance"] = google_view(allowance(account, result))
    except Exception:
        result["allowance"] = None
    return result
