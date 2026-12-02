"""Opt-in read of monthly Cloud Billing Standard usage cost export totals.

CLOUDOPS_GCP_BILLING_EXPORT is a local JSON object. To enable queries, set enabled
to true and supply ownerProject, dataProject, dataset, table, location,
queryProject, queryBillingAccount (bare ID), scope (billing_account or project),
and maximumBytesBilled (positive integer). The query project is charged for
queries. The table must be the Standard export for the owner's billing account.
"""

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, localcontext
import json
import os
import re
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


BIGQUERY_API = "https://bigquery.googleapis.com/bigquery/v2"
_PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]"
_BILLING_ACCOUNT = r"[A-Za-z0-9]{6}(?:-[A-Za-z0-9]{6}){2}"
_IDENTIFIERS = {
    "ownerProject": _PROJECT,
    "dataProject": _PROJECT,
    "dataset": r"[A-Za-z0-9_]{1,1024}",
    "table": r"gcp_billing_export_v1_[A-Za-z0-9]{6}(?:_[A-Za-z0-9]{6}){2}",
    "location": r"[A-Za-z0-9-]{1,40}",
    "queryProject": _PROJECT,
    "queryBillingAccount": _BILLING_ACCOUNT,
}
_COST_TYPES = {
    "usageCost": "regular", "tax": "tax", "adjustments": "adjustment", "rounding": "rounding error",
}
_RESULT_FIELDS = ("currency", *_COST_TYPES, "other", "credits", "exportTime")


def current_invoice_month(now):
    """Select the current invoice month at the Pacific calendar boundary."""
    try:
        return now.astimezone(ZoneInfo("America/Los_Angeles")).strftime("%Y-%m")
    except ZoneInfoNotFoundError:
        # Windows can lack IANA data. Under current US rules, midnight on the
        # first of each April through November is PDT; the other starts are PST.
        utc = now.astimezone(timezone.utc)
        offset = 7 if 4 <= utc.month <= 11 else 8
        return (utc - timedelta(hours=offset)).strftime("%Y-%m")


def local_config(project):
    raw = os.environ.get("CLOUDOPS_GCP_BILLING_EXPORT")
    if not raw:
        return None, "EXPORT_READER_DISABLED"
    try:
        config = json.loads(raw)
    except (ValueError, RecursionError):
        return None, "INVALID_EXPORT_CONFIG"
    if isinstance(config, dict) and config.get("enabled") is False:
        return None, "EXPORT_READER_DISABLED"
    if not isinstance(config, dict) or config.get("enabled") is not True:
        return None, "INVALID_EXPORT_CONFIG"
    for key, pattern in _IDENTIFIERS.items():
        value = config.get(key)
        if not isinstance(value, str) or not re.fullmatch(pattern, value):
            return None, "INVALID_EXPORT_CONFIG"
    cap = config.get("maximumBytesBilled")
    if config.get("scope") not in ("billing_account", "project") or type(cap) is not int or not 0 < cap < 2**63:
        return None, "INVALID_EXPORT_CONFIG"
    if config["ownerProject"] != project:
        return None, "EXPORT_READER_DISABLED"
    return config, None


def _query_request(config, billing_id, month):
    table = f'{config["dataProject"]}.{config["dataset"]}.{config["table"]}'
    columns = [f"SUM(IF(cost_type = '{kind}', amount, 0)) AS {key}" for key, kind in _COST_TYPES.items()]
    known = ", ".join(f"'{kind}'" for kind in _COST_TYPES.values())
    columns.extend((
        f"SUM(IF(cost_type IN ({known}), 0, amount)) AS other",
        "SUM(credits_amount) AS credits",
        "FORMAT_TIMESTAMP('%Y-%m-%dT%H:%M:%E*S%Ez', MAX(export_time), 'UTC') AS exportTime",
    ))
    filters = ["billing_account_id = @billing_account", "invoice.month = @invoice_month"]
    parameters = {"billing_account": billing_id, "invoice_month": month.replace("-", "")}
    project_scoped = config["scope"] == "project"
    if project_scoped:
        filters.append("project.id = @owner_project")
        parameters["owner_project"] = config["ownerProject"]

    # Bound the invoice month, not the usage date. Prior usage and later
    # corrections can belong to this invoice month. Sum credits once per row.
    sql = f"""
WITH lines AS (
  SELECT currency, cost_type, export_time, CAST(cost AS NUMERIC) AS amount,
         COALESCE((SELECT SUM(CAST(credit.amount AS NUMERIC))
                   FROM UNNEST(credits) AS credit), 0) AS credits_amount
  FROM `{table}`
  WHERE {" AND ".join(filters)}
)
SELECT currency, {", ".join(columns)}
FROM lines
GROUP BY currency
"""
    return {
        "query": sql,
        "location": config["location"],
        "useLegacySql": False,
        "useQueryCache": True,
        "parameterMode": "NAMED",
        "queryParameters": [
            {"name": key, "parameterType": {"type": "STRING"}, "parameterValue": {"value": value}}
            for key, value in parameters.items()
        ],
        "maximumBytesBilled": str(config["maximumBytesBilled"]),
        "maxResults": 2,
        "timeoutMs": 6500,
        "jobTimeoutMs": "10000",
    }


def _result(data, expected_currency):
    if data.get("jobComplete") is not True:
        return None, "QUERY_PENDING"
    if data.get("errors"):
        return None, "QUERY_RESULT_UNAVAILABLE"
    row_count = data.get("totalRows")
    if row_count == "0" and not data.get("rows"):
        return None, "NO_INVOICE_ROWS"
    if isinstance(row_count, str) and re.fullmatch(r"[0-9]{1,20}", row_count) and int(row_count) > 1:
        return None, "CURRENCY_MISMATCH"
    if row_count != "1" or data.get("pageToken"):
        return None, "INVALID_QUERY_RESULT"
    try:
        if tuple(f["name"] for f in data["schema"]["fields"]) != _RESULT_FIELDS:
            return None, "INVALID_QUERY_RESULT"
        row, = data["rows"]
        values = dict(zip(_RESULT_FIELDS, (f["v"] for f in row["f"]), strict=True))
        currency = values.pop("currency")
        if not isinstance(currency, str) or not re.fullmatch(r"[A-Z]{3}", currency):
            return None, "CURRENCY_MISMATCH"
        if expected_currency and currency != expected_currency:
            return None, "CURRENCY_MISMATCH"
        export_time = datetime.fromisoformat(values.pop("exportTime"))
        if export_time.utcoffset() is None:
            return None, "INVALID_QUERY_RESULT"
        if not all(isinstance(v, str) and re.fullmatch(r"-?[0-9]{1,29}(?:\.[0-9]{1,9})?", v)
                   for v in values.values()):
            return None, "INVALID_QUERY_RESULT"
        cost = {key: Decimal(value) for key, value in values.items()}
        with localcontext() as context:
            context.prec = 40
            cost["net"] = sum(cost.values())
        return {"currency": currency, "exportTime": export_time.astimezone(timezone.utc).isoformat(),
                "cost": {key: float(value) for key, value in cost.items()}}, None
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        return None, "INVALID_QUERY_RESULT"


def read_standard_export(config, billing_name, field, metadata_field, read, billing_api):
    """Read one exact table and submit an aggregate only after a bounded dry run."""
    project_scope = config["scope"] == "project"
    field.update(source="BigQuery · Cloud Billing 标准导出", scopeType=config["scope"],
                 scope="单项目 · 当前发票账期" if project_scope else "计费账号 · 当前发票账期")
    metadata_field.update(source="BigQuery API · Cloud SDK", scope="已配置的标准费用导出表")
    billing_id = billing_name.removeprefix("billingAccounts/")
    if not re.fullmatch(_BILLING_ACCOUNT, billing_id) or config["table"] != (
        "gcp_billing_export_v1_" + billing_id.replace("-", "_")
    ):
        field.update(reason="EXPORT_ACCOUNT_MISMATCH", detail="配置的导出表与当前计费账号无法匹配。")
        metadata_field.update(reason=field["reason"], detail=field["detail"])
        return

    table_path = f'projects/{config["dataProject"]}/datasets/{config["dataset"]}/tables/{config["table"]}'
    metadata, reason = read(f"{BIGQUERY_API}/{table_path}", fields="type,location")
    if metadata is None or metadata.get("type") != "TABLE" or str(metadata.get("location", "")).lower() != config["location"].lower():
        field.update(reason=reason or "EXPORT_TABLE_MISMATCH", detail="无法验证标准导出表和位置。")
        metadata_field.update(reason=field["reason"], detail=field["detail"])
        return
    metadata_field.update(status="official", value=1, detail="已读取配置的标准导出表元数据。")

    query_project = config["queryProject"]
    charge, reason = read(f"{billing_api}/projects/{query_project}/billingInfo", user_project=query_project,
                          fields="billingAccountName,billingEnabled")
    if (charge is None or charge.get("billingEnabled") is not True
            or charge.get("billingAccountName") != f'billingAccounts/{config["queryBillingAccount"]}'):
        field.update(reason=reason or "QUERY_BILLING_MISMATCH", detail="查询项目的计费归属无法验证。")
        return

    url = f"{BIGQUERY_API}/projects/{query_project}/queries"
    request = _query_request(config, billing_id, field["invoiceMonth"])
    dry_run, reason = read(url, body={**request, "dryRun": True}, user_project=query_project,
                           fields="totalBytesProcessed")
    estimate = dry_run.get("totalBytesProcessed") if dry_run is not None else None
    if not isinstance(estimate, str) or not re.fullmatch(r"[0-9]{1,19}", estimate):
        field.update(reason=reason or "QUERY_ESTIMATE_UNAVAILABLE", detail="无法核实查询扫描量。")
        return
    if int(estimate) > config["maximumBytesBilled"]:
        field.update(reason="QUERY_BYTE_LIMIT", detail="预估扫描量超过本机设置的查询上限。")
        return

    response, reason = read(url, body=request, user_project=query_project,
                            fields="jobComplete,totalRows,pageToken,schema(fields(name)),rows,errors(reason)")
    if response is None:
        field.update(reason=reason, detail="标准导出金额查询暂不可用。")
        return
    totals, reason = _result(response, field.get("currency"))
    if totals is None:
        detail = "当前发票账期尚无可见导出记录。" if reason == "NO_INVOICE_ROWS" else "标准导出暂未返回可核实的单币种合计。"
        field.update(status="unknown", reason=reason, detail=detail)
        return
    detail = "标准导出已上报金额，可能随补报、税费或抵扣而变化。"
    if project_scope:
        detail += "单项目口径仅含归属到该项目的记录。"
    field.pop("reason", None)
    field.update(status="official", value=totals["cost"]["net"], detail=detail, **totals)
