"""Allowlisted panel projection. Unlisted fields and free-form diagnostics stay on A1."""
import math
import re


def fields(names):
    return dict.fromkeys(names.split(), None)


def project(value, schema):
    if value is None:
        return None
    if isinstance(schema, dict):
        if not isinstance(value, dict):
            raise ValueError("Expected an object in snapshot")
        return {key: project(value[key], rule) for key, rule in schema.items() if key in value}
    if isinstance(schema, list):
        if not isinstance(value, list):
            raise ValueError("Expected an array in snapshot")
        return [project(item, schema[0]) for item in value]
    if type(value) in (bool, int) or (type(value) is float and math.isfinite(value)):
        return value
    if isinstance(value, str):
        return safe_text(value)
    raise ValueError("Expected a scalar in snapshot")


SENSITIVE_TEXT = re.compile(
    r"https?://|://|-----BEGIN|(?:bearer|password|secret|token)\s*[:= ]|"
    r"\b(?:ya29\.|sk-[a-z0-9]|gh[pousr]_|github_pat_|xox[baprs]-|eyJ[A-Za-z0-9_-]+\.)|"
    r"[A-Za-z0-9_+/-]{40,}|[^\s@]+@[^\s@]+\.[^\s@]+",
    re.IGNORECASE,
)


def safe_text(value):
    return value if len(value) <= 300 and not SENSITIVE_TEXT.search(value) and (not value or value.isprintable()) else None


GPU = fields("index name percent totalMiB usedMiB clockMHz temperature watts")
SAMPLE = {
    **fields("cpuCount cpuPercent memoryPercent memoryTotalGiB memoryUsedGiB diskPercent "
             "diskTotalGiB diskUsedGiB load rxMbps txMbps uptimeDays osName"),
    "gpus": [GPU], "cores": [fields("index percent")], "disks": [fields("name readMBps writeMBps")],
}
HOST_POINT = {**fields("account name cpuPercent memoryPercent diskPercent rxMbps txMbps"),
              "gpus": [GPU], "clashDelay": fields("checkedAt milliseconds node")}
COUNTER = fields("at bootSeconds id interface monthRxBytes monthTxBytes rxBytes txBytes since through")
METER = {**fields("start end observedSince observedThrough interface rxBytes txBytes source stale status"),
         "counter": COUNTER}
TRAFFIC = {
    **fields("coverage limitBytes periodLabel planLabel remainingBytes rxBytes txBytes source"),
    "host": METER, "plan": fields("cycle direction frequency label limit source unit"),
    "remaining": fields("bytes status"),
}
HOST = {
    **fields("account name spec scope providerIp"),
    "sample": SAMPLE, "traffic": TRAFFIC, "ssTraffic": METER,
    "clashDelay": HOST_POINT["clashDelay"],
}
MONEY = fields("amount total currency asOf expires source historical")
CHECK = fields("asOf value currency unit invoiceMonth exportTime status scope scopeType source "
               "consolePermission visibleDatasets")
ALLOWANCE = {
    "balance": MONEY, "actualSpend": CHECK, "billingExport": CHECK, "budget": CHECK, "computeEstimate": CHECK,
    "metrics": [fields("label latest_bucket_end limit limit_basis observed outside_home_observed "
                       "paid_reference_limit paid_reference_risk projected projection_basis risk scope source state unit")],
    "plan": fields("consoleChecked ends_at kind lifecycle ospRead paid_a1_eligibility paymentModel "
                   "plan planSource source state tier"),
}
ACCOUNT = {
    **fields("id name type scope recorded"),
    "reportedWallet": MONEY, "reportedGrant": MONEY, "reportedGrantBalance": MONEY,
    "reportedTraffic": fields("asOf source total used unit"),
    "cloud": {**fields("billing billingEnabled"), "allowance": ALLOWANCE,
              "monthCost": fields("amount currency start end"), "storage": fields("count gib scope"),
              "vms": [fields("name location spec state")]},
    "providerData": {
        **fields("checkedAt matchedIp status visibleInstances historical lastAttemptAt"),
        "balance": MONEY, "coverage": fields("candidateCount verifiedCount"),
        "instance": fields("billingCycle nextDueDate powerState serviceState"),
        "traffic": fields("remainingBytes status"),
    },
}
ASSETS = {
    "updated": None, "hosts": [HOST], "accounts": [ACCOUNT],
    "domains": [{**fields("account name scope expires autoRenew recorded registration"),
                 "providerData": {**fields("autoRenew expiresAt"),
                                  "records": [fields("host line status ttl type")]}}],
    "dashboard": [fields("source id group title spec account name networkAnchor")],
    "network": {
        "emergencyUsage": fields("checkedAt download expire remainingBytes total unit upload"),
        "failover": {**fields("checkedAt current enabled"), "paths": [fields("healthy name")]},
    },
    "egress": fields("matches expected milliseconds"),
    "history": [{**fields("at egressMs egressMatch"), "hosts": [HOST_POINT],
                 "finance": [fields("account amount asOf currency kind")]}],
}
RESOURCE = {**fields("at sampleAt available"), "sample": SAMPLE}
RESOURCE_POINT = {**fields("at available cpuPercent memoryPercent"), "gpus": [GPU]}
RESOURCES = {
    "updated": None,
    "hosts": {"local": RESOURCE, "compute": RESOURCE, "laptop-example": RESOURCE},
    "history": {"local": [RESOURCE_POINT], "compute": [RESOURCE_POINT], "laptop-example": [RESOURCE_POINT]},
    "colab": {"account-1": {**fields("at active balance rate status"), "eligibleGpus": [None], "eligibleTpus": [None]}},
}
BUCKET = fields("boundaryEstimated coveredSeconds end rxBytes start txBytes")
LIVE = {
    "updated": None, "hosts": [HOST],
    "offsite": fields("scope checkedAt state sampleOk httpStatus tlsVerified certificateExpires "
                      "consecutiveFailures lastFailureAt lastRecoveryAt"),
    "trafficUsage": {**fields("schemaVersion updatedAt timeZone"),
                     "series": [{**fields("account host meter observedThrough"),
                                 "windows": {key: [BUCKET] for key in ("5m", "1h", "1d")}}]},
    "history": [{"at": None, "hosts": [HOST_POINT]}],
}
HEALTH = {
    **fields("updated start"),
    "services": [{**fields("key name protocol location status last availability samples ping"),
                  "history": [None], "latencies": [None]}],
    "certificates": fields("lax-api apex-https"),
}
SNAPSHOTS = {"assets.json": ASSETS, "resources.json": RESOURCES, "live.json": LIVE, "health.json": HEALTH}
