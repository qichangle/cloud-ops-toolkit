"""Read-only Google Cloud allowance fields for the private owner snapshot."""

from datetime import datetime, timezone
import os
import re
import subprocess
import sys
from time import monotonic
from urllib.parse import quote

from cloud_inventory import GCP_MCP, gcp_resources
from gcp_billing_export import BIGQUERY_API, current_invoice_month, local_config, read_standard_export


BILLING_API = "https://cloudbilling.googleapis.com/v1"
BILLING_CONSOLE = "https://console.cloud.google.com/billing"
PERMISSIONS = {
    "actualSpend": "billing.accounts.getSpendingInformation",
    "trialCredit": "billing.credits.list",
    "trialExpires": "billing.credits.list",
    "budget": "billing.budgets.list",
    "billingExport": "billing.accounts.getUsageExportSpec",
}


def _field(as_of, source, scope, detail, status="unknown", **extra):
    return {
        "status": status,
        "value": None,
        "source": source,
        "asOf": as_of,
        "scope": scope,
        "detail": detail,
        **extra,
    }


def _credentials(account):
    if GCP_MCP not in sys.path:
        sys.path.insert(0, GCP_MCP)
    from server import credentials
    from authorize import SCOPES
    from google.oauth2.credentials import Credentials

    path = account.get("credentialFile")
    if not path:
        return credentials()
    auth = Credentials.from_authorized_user_file(path)
    if set(auth.scopes or ()) != set(SCOPES):
        raise ValueError("Expected the project read-only OAuth scopes")
    return auth


def _read_billing(result, read, project):
    billing = result["billing"]
    info = read(
        f"{BILLING_API}/projects/{project}/billingInfo", fields="billingEnabled,billingAccountName",
    ) or {}
    enabled = info.get("billingEnabled")
    if isinstance(enabled, bool):
        billing.update(status="official", value=enabled, detail="")
    name = info.get("billingAccountName")
    if not isinstance(name, str) or not re.fullmatch(r"billingAccounts/[A-Za-z0-9-]+", name):
        return

    endpoint = f"{BILLING_API}/{name}"
    metadata = read(endpoint, fields="open,currencyCode") or {}
    if isinstance(metadata.get("open"), bool):
        billing["accountOpen"] = metadata["open"]
    currency = metadata.get("currencyCode")
    if isinstance(currency, str) and re.fullmatch(r"[A-Z]{3}", currency):
        for key in ("billing", "actualSpend", "trialCredit", "computeEstimate"):
            result[key]["currency"] = currency

    # This POST tests the caller's permissions and has no side effects.
    check = read(
        f"{endpoint}:testIamPermissions", body={"permissions": sorted(set(PERMISSIONS.values()))},
    )
    if check is not None:
        granted = check.get("permissions", [])
        for key, permission in PERMISSIONS.items():
            result[key]["consolePermission"] = permission in granted
    return name


def _read_inventory(read, project):
    endpoint = f"https://compute.googleapis.com/compute/v1/projects/{project}"

    def query(url, **params):
        page = read(url, **params)
        if page is None:
            raise ValueError("Compute Engine inventory is unavailable")
        return page

    # The estimate only needs to prove both collections are empty, across all scopes.
    try:
        for collection in ("instances", "disks"):
            if any(True for _ in gcp_resources(query, endpoint, collection, "id")):
                return None
    except ValueError:
        return None
    return {"vms": [], "storage": {"count": 0, "gib": 0}}


def _ops_token(project):
    from authorize import STATE, SDK_LIB

    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("CLOUDSDK_")}
    env.update(
        CLOUDSDK_CONFIG=str(STATE / "gcloud-ops"),
        CLOUDSDK_CORE_DISABLE_PROMPTS="1",
        CLOUDSDK_CORE_DISABLE_FILE_LOGGING="1",
        CLOUDSDK_CORE_LOG_HTTP="0",
    )
    command = SDK_LIB.parent / "bin" / "gcloud.cmd"
    proc = subprocess.run(
        [str(command), "auth", "print-access-token", f"--project={project}", "--quiet"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=12,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), check=False,
    )
    token = proc.stdout.strip()
    if proc.returncode == 0 and re.fullmatch(r"[A-Za-z0-9._~-]+", token):
        return token
    return None


def _pages(read, url, key, **params):
    items = []
    received = set()
    while True:
        page, reason = read(url, **params)
        if page is None:
            return None, reason
        items.extend(page.get(key, []))
        token = page.get("nextPageToken")
        if not token:
            return items, None
        if token in received:
            return None, "INVALID_PAGE_TOKEN"
        received.add(token)
        params["pageToken"] = token


def _read_budget(field, read, billing_name):
    url = f"https://billingbudgets.googleapis.com/v1/{billing_name}/budgets"
    budgets, reason = _pages(read, url, "budgets", pageSize=100, fields=(
        "nextPageToken,budgets(amount(specifiedAmount(currencyCode,units,nanos),lastPeriodAmount),"
        "thresholdRules(thresholdPercent,spendBasis),spendCap(outputState),"
        "budgetFilter(calendarPeriod,customPeriod(startDate(year,month,day),endDate(year,month,day)),"
        "creditTypesTreatment,creditTypes,projects,services,subaccounts,resourceAncestors,labels))"
    ))
    field["source"] = "Cloud Billing Budgets API · Cloud SDK"
    if budgets is None:
        issue = "Cloud Billing Budgets API 未启用。" if reason == "SERVICE_DISABLED" else "Cloud SDK 暂无法读取预算配置。"
        field.update(reason=reason, detail=issue + "可在控制台查看并手工登记月度告警预算。")
        return

    limits = []
    for budget in budgets:
        period = budget.get("budgetFilter", {})
        limits.append({
            "amount": budget.get("amount"),
            "thresholdRules": budget.get("thresholdRules", []),
            "calendarPeriod": period.get("calendarPeriod"),
            "customPeriod": period.get("customPeriod"),
            "spendCap": budget.get("spendCap"),
            "hasResourceFilters": any(period.get(key) for key in (
                "projects", "services", "subaccounts", "resourceAncestors", "labels",
            )),
            "creditTypesTreatment": period.get("creditTypesTreatment"),
        })
    field.update(
        status="official", value=len(limits), limits=limits,
        detail="关联计费账号的预算配置。普通预算仅告警，Compute Engine 暂无这类支出上限。",
    )


def _read_export(field, read, project, billing_name):
    url = f"{BIGQUERY_API}/projects/{project}/datasets"
    datasets, reason = _pages(
        read, url, "datasets", all="true", maxResults=100, fields="nextPageToken,datasets(datasetReference(datasetId))",
    )
    field.update(
        source="BigQuery API · Cloud SDK", scope="当前项目 · 可见数据集中的标准费用导出表",
        detail="当前项目元数据读取失败。账号的导出目标可在控制台核对。",
    )
    if datasets is None:
        field["reason"] = reason
        return

    field["visibleDatasets"] = len(datasets)
    table = "gcp_billing_export_v1_" + billing_name.rsplit("/", 1)[-1].replace("-", "_")
    tables = []
    fields = ("type", "numRows", "location", "creationTime", "lastModifiedTime")
    for dataset in datasets:
        name = quote(dataset["datasetReference"]["datasetId"], safe="")
        metadata, reason = read(f"{url}/{name}/tables/{table}", fields=",".join(fields))
        if metadata is not None:
            tables.append({key: metadata[key] for key in fields if key in metadata})
        elif reason != "HTTP_404":
            field.update(
                status="unknown", reason=reason,
                detail="部分可见数据集的表元数据暂不可读。账号的导出目标可在控制台核对。",
            )
            return

    field.update(
        status="official", value=len(tables), tables=tables,
        detail="读取当前项目中可见的标准导出表元数据。账号导出目标可能位于其他项目。",
    )


def _read_ops(result, project, billing_name, export_config=None):
    if not billing_name or not re.fullmatch(r"[a-z0-9-]+", project):
        return
    try:
        token = _ops_token(project)
    except (OSError, subprocess.SubprocessError):
        return
    if not token:
        return

    from requests import RequestException, Session

    deadline = monotonic() + 13
    with Session() as session:
        session.headers.update(Authorization=f"Bearer {token}", **{"X-Goog-User-Project": project})

        def read(url, body=None, user_project=None, **params):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None, "TIMEOUT"
            try:
                response = session.request(
                    "GET" if body is None else "POST", url, params=params, json=body,
                    headers={"X-Goog-User-Project": user_project} if user_project else None,
                    timeout=min(4 if body is None else 8, remaining), allow_redirects=False,
                )
            except RequestException:
                return None, "REQUEST_FAILED"
            try:
                data = response.json()
            except ValueError:
                if response.status_code == 200:
                    return None, "INVALID_RESPONSE"
                data = {}
            if not isinstance(data, dict):
                return None, "INVALID_RESPONSE"
            if response.status_code == 200:
                return data, None
            for item in data.get("error", {}).get("details", []):
                reason = item.get("reason")
                if reason in {"SERVICE_DISABLED", "ACCESS_TOKEN_SCOPE_INSUFFICIENT", "IAM_PERMISSION_DENIED"}:
                    return None, reason
            return None, f"HTTP_{response.status_code}"

        billing, _ = read(
            f"{BILLING_API}/projects/{project}/billingInfo", fields="billingAccountName",
        )
        if billing is None or billing.get("billingAccountName") != billing_name:
            return
        _read_budget(result["budget"], read, billing_name)
        if export_config is None:
            _read_export(result["billingExport"], read, project, billing_name)
        descriptors, reason = read(
            f"https://monitoring.googleapis.com/v3/projects/{project}/metricDescriptors",
            filter='metric.type = "compute.googleapis.com/instance/cpu/utilization"', pageSize=1,
            fields="metricDescriptors(type)",
        )
        field = result["monitoring"]
        field.update(source="Cloud Monitoring API · Cloud SDK", scope="当前项目 · 指标元数据")
        if descriptors is None:
            field.update(reason=reason, detail="Cloud SDK 暂无法读取指标元数据。")
        else:
            field.update(status="official", value=True, detail="指标元数据可读。结算费用见 Cloud Billing。")
        if export_config is not None:
            deadline = monotonic() + 18
            read_standard_export(export_config, billing_name, result["actualSpend"], result["billingExport"],
                                 read, BILLING_API)
            result["actualSpend"]["asOf"] = datetime.now(timezone.utc).isoformat(timespec="seconds")


def allowance(account, cloud=None, *, read_only_session=None):
    """Return allowance fields, optionally reusing the same poll's cloud inventory.

    asOf is the time the snapshot was checked. An unavailable value is null.
    consolePermission, when present, describes IAM access on the linked billing
    account. The console links require a signed-in user and carry no account IDs.
    Set account["gcloudOps"] to True to allow extra metadata GETs with the
    existing local Cloud SDK login for the same linked billing account. The
    local CLOUDOPS_GCP_BILLING_EXPORT configuration separately opts in to queries.
    """
    now = datetime.now(timezone.utc)
    as_of = now.isoformat(timespec="seconds")
    linux = sys.platform.startswith("linux")
    export_config, export_reason = (None, "EXPORT_READER_DISABLED") if linux else local_config(account.get("project"))
    result = {
        "billing": _field(as_of, "Cloud Billing API", "项目计费绑定", "计费状态暂不可读。"),
        "actualSpend": _field(
            as_of, "Cloud Billing Reports", "计费账号 · 当前发票账期",
            "可在 Reports 查费用，在 Cost table 核对已结算账期。",
            status="unavailable", url=f"{BILLING_CONSOLE}/reports", exportTime=None,
            invoiceMonth=current_invoice_month(now), scopeType="billing_account",
            reason=export_reason or "EXPORT_READ_UNAVAILABLE",
        ),
        "trialCredit": _field(
            as_of, "Cloud Billing Credits", "计费账号 · 试用欢迎金",
            "实际余额见控制台 Credits。欢迎金的一般条款为 US$300、90 天。",
            url=f"{BILLING_CONSOLE}/credits",
        ),
        "trialExpires": _field(
            as_of, "Cloud Billing Credits", "计费账号 · 试用欢迎金",
            "以控制台 Credits 中对应欢迎金的结束日期为准。",
            url=f"{BILLING_CONSOLE}/credits",
        ),
        "computeEstimate": _field(
            as_of, "Compute Engine API", "单项目 · 当前 VM 与持久磁盘存量",
            "库存或适用费率不足，无法可靠估算。",
            unit="hour",
        ),
        "budget": _field(
            as_of, "Cloud Billing Budgets API", "计费账号 · 预算配置",
            "当前 OAuth scope 无法读取预算。可在控制台查看并手工登记月度告警预算。"
            "普通预算仅告警，Compute Engine 不在支出上限支持范围内。",
            status="unavailable", url=f"{BILLING_CONSOLE}/budgets",
        ),
        "billingExport": _field(
            as_of, "BigQuery API", "计费账号 · 费用导出",
            "现有 OAuth scope 无法读取 BigQuery，导出是否配置可在控制台核对。",
            status="unavailable", url=f"{BILLING_CONSOLE}/export",
        ),
        "monitoring": _field(
            as_of, "Cloud Monitoring API", "项目 · 监控指标",
            "现有 OAuth scope 无法读取监控指标。结算费用见 Cloud Billing。",
            status="unavailable",
        ),
    }
    spend = result["actualSpend"]
    export_detail = {
        "EXPORT_READER_DISABLED": "标准费用导出读取尚未启用。",
        "INVALID_EXPORT_CONFIG": "标准费用导出的本机配置无效。",
    }.get(export_reason, "标准费用导出暂无法读取。")
    spend["detail"] = export_detail + spend["detail"]
    if export_config is not None and export_config["scope"] == "project":
        spend.update(scopeType="project", scope="单项目 · 当前发票账期")
    if cloud is not None:
        enabled = cloud.get("billingEnabled")
        if not isinstance(enabled, bool):
            enabled = cloud.get("billing")
        if isinstance(enabled, bool):
            result["billing"].update(status="official", value=enabled, detail="")

    if not linux:
        try:
            auth = _credentials(account)
            from google.auth.transport.requests import AuthorizedSession
        except Exception:
            auth = None

    if linux and read_only_session is not None:
        project = quote(account["project"], safe="")
        deadline = monotonic() + 12

        def read(url, body=None, **params):
            remaining = deadline - monotonic()
            if remaining <= 0:
                return None
            try:
                response = read_only_session.request(
                    "GET" if body is None else "POST", url, params=params, json=body,
                    timeout=min(4, remaining), allow_redirects=False,
                )
                if response.status_code == 200:
                    data = response.json()
                    if isinstance(data, dict):
                        return data
            except Exception:
                pass
            return None

        _read_billing(result, read, project)
        for key in ("budget", "billingExport", "monitoring"):
            result[key]["detail"] = "A1 尚未接入此来源，可在 Google Cloud 控制台核对。"
    elif not linux and auth is not None and account.get("project"):
        project = quote(account["project"], safe="")
        deadline = monotonic() + 16
        with AuthorizedSession(auth, refresh_timeout=6, max_refresh_attempts=0) as session:
            session.headers["X-Goog-User-Project"] = account["project"]

            def read(url, body=None, **params):
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return None
                try:
                    response = session.request(
                        "GET" if body is None else "POST", url, params=params, json=body,
                        timeout=min(6, remaining), max_allowed_time=remaining, allow_redirects=False,
                    )
                    if response.status_code == 200:
                        data = response.json()
                        if isinstance(data, dict):
                            return data
                except Exception:
                    # Transport errors can contain resource names or authorization details.
                    pass
                return None

            billing_name = _read_billing(result, read, project)
            if cloud is None:
                cloud = _read_inventory(read, project)
        if account.get("gcloudOps") is True:
            _read_ops(result, account["project"], billing_name, export_config)

    if cloud is not None and cloud.get("vms") == []:
        storage = cloud.get("storage") or {}
        count, gib = storage.get("count"), storage.get("gib")
        if type(count) is int and type(gib) is int and count == gib == 0:
            result["computeEstimate"].update(
                status="estimated", value=0,
                detail="当前无 VM 或持久磁盘。此前用量、公网 IP、快照、流量与其他服务费用另计。",
            )
    return result
