"""Read OCI allowances, metered usage and inventory without exporting account identifiers."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import json
import math
import os
from pathlib import Path
import re
import time

import oci


OPTIONS = {"timeout": (4, 7), "retry_strategy": oci.retry.NoneRetryStrategy()}
CONFIG_FILE = os.environ.get("CLOUDOPS_OCI_CONFIG", str(Path.home() / ".oci/config"))
SOURCES = {
    "always_free": "https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm",
    "price_list": "https://www.oracle.com/cloud/price-list/",
    "cost_analysis": "https://docs.oracle.com/en-us/iaas/Content/Billing/Concepts/costanalysisoverview.htm",
    "billing_details": "https://docs.oracle.com/en-us/iaas/Content/GSG/Concepts/console_topic-AccountCenter-Billing.htm",
    "trial_promotion": "https://www.oracle.com/anz/contracts/docs/paas_iaas_universal_credits_3940775.pdf?download=false#page=294",
    "subscription_api": "https://docs.oracle.com/en-us/iaas/tools/python/latest/api/onesubscription.html",
    "stopped_instances": "https://docs.oracle.com/en-us/iaas/Content/Compute/Tasks/resource-billing-stopped-instances.htm",
}

# Billing SKUs and units, rather than resource names or localized descriptions.
METERS = {
    "B93297": ("a1_ocpu_hours", {"ocpu per hour", "ocpu hours"}),
    "B93298": ("a1_gib_hours", {"gigabyte per hour", "gb hours", "gigabyte hours"}),
    "B88327": ("outbound_gb", {"gb months", "gigabyte outbound data transfer per month"}),
}
A1_REFERENCES = {
    "a1_ocpu_hours": ("OCPU·h", 1500, 3000),
    "a1_gib_hours": ("GB·h", 9000, 18000),
}


def iso(value):
    return value.astimezone(dt.timezone.utc).isoformat(timespec="seconds") if value else None


def number(value):
    try:
        amount = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return amount if math.isfinite(amount) and amount >= 0 else None


def rows(call, *args, **kwargs):
    data = oci.pagination.list_call_get_all_results(call, *args, **kwargs).data
    return data if isinstance(data, list) else data.items or []


def attempt(call, *args, **kwargs):
    try:
        return call(*args, **kwargs), None
    except oci.exceptions.ServiceError as exc:
        if exc.status in (401, 403):
            reason = "access_denied"
        elif exc.status == 404 and exc.code:
            reason = "access_denied_or_not_found"
        elif exc.status == 400:
            reason = "request_rejected"
        else:
            reason = "service_unavailable"
        return None, reason
    except oci.exceptions.RequestException:
        return None, "service_unavailable"
    except Exception:
        return None, "unavailable"


def currency(value):
    code = value if isinstance(value, str) else getattr(value, "iso_code", None)
    return code if re.fullmatch(r"[A-Z]{3}", code or "") else None


def tenancy_plan(config):
    """Read billing evidence without including account IDs or payment instruments."""
    root = config["tenancy"]
    client = oci.tenant_manager_control_plane.SubscriptionClient(config, **OPTIONS)
    active = [entry for entry in rows(client.list_subscriptions, compartment_id=root)
              if entry.service_name == "CLOUDCM" and entry.lifecycle_state == "ACTIVE"]
    if len(active) != 1:
        return {}
    detail = client.get_subscription(active[0].id).data
    return {"paymentModel": detail.payment_model, "tier": detail.subscription_tier,
            "lifecycle": detail.lifecycle_state}


def billing_plan(config):
    client = oci.osp_gateway.SubscriptionServiceClient(config, **OPTIONS)
    records = rows(client.list_subscriptions, osp_home_region=config["region"], compartment_id=config["tenancy"])
    plans = {entry.plan_type for entry in records}
    return plans.pop() if len(plans) == 1 and plans <= {"PAYG","FREE_TIER"} else None


def subscription_rows(call, *args, **kwargs):
    # The SDK's pagination helper retries each page independently of client retry settings.
    # Call the endpoint directly so subscription_read controls retry timing and captures the HTTP status.
    result = []
    while True:
        response = call(*args, **kwargs)
        data = response.data
        result.extend(data if isinstance(data, list) else data.items or [])
        if not response.has_next_page:
            return result
        kwargs["page"] = response.next_page


def subscription_read(call, *args, **kwargs):
    # A valid subscription can intermittently return a 404 without an OCI error code.
    for delay in (0, 0.4, 0.8):
        if delay:
            time.sleep(delay)
        try:
            return subscription_rows(call, *args, **kwargs), None
        except oci.exceptions.ServiceError as exc:
            detail = f"HTTP {exc.status}"
            if exc.status in (401, 403):
                return None, ("access_denied", detail)
            if exc.status == 404:
                if exc.code:
                    if exc.code == "NotAuthorizedOrNotFound":
                        detail += "（NotAuthorizedOrNotFound）"
                    return None, ("access_denied_or_not_found", detail)
                detail += "（无 OCI 错误码）"
            elif exc.status == 400:
                return None, ("request_rejected", detail)
            elif exc.status not in (408, 429, 500, 502, 503, 504):
                return None, ("service_unavailable", detail)
        except oci.exceptions.ConnectTimeout:
            detail = "建立网络连接超时"
        except oci.exceptions.RequestException:
            detail = "网络连接或读取失败"
        except Exception:
            return None, ("unavailable", "SDK 无法解析或处理响应")
    return None, ("service_unavailable", detail)


def empty_subscription(state):
    return (
        {"state": state, "kind": "unknown", "ends_at": None, "paid_a1_eligibility": "unverified",
         "source": "OCI OneSubscription"},
        {"state": state, "remaining": None, "currency": None, "expires_at": None,
         "source": "OCI OneSubscription · 促销额度"},
    )


def subscription_info(config, now):
    root = config["tenancy"]
    org = oci.onesubscription.OrganizationSubscriptionClient(config, **OPTIONS)
    subscriptions, error = subscription_read(org.list_organization_subscriptions, root)
    if error:
        state, detail = error
        summary, credits = empty_subscription(state)
        return summary, dict(credits, read_error=f"组织订阅查询：{detail}")
    active = [item for item in subscriptions if item.status == "ACTIVE"
              and item.service_name == "Universal Credits"
              and (item.time_start is None or item.time_start <= now)
              and (item.time_end is None or now < item.time_end)]
    if len(active) != 1:
        reason = "ambiguous" if active else "no_active_subscription_reported"
        detail = "有多个有效的通用点数订阅" if active else "未返回有效的通用点数订阅"
        summary, credits = empty_subscription(reason)
        return summary, dict(credits, read_error=f"组织订阅查询：{detail}")

    item = active[0]
    summary, credits = empty_subscription("unknown")
    summary.update(state="active", kind="universal_credits", ends_at=iso(item.time_end))
    client = oci.onesubscription.SubscriptionClient(config, **OPTIONS)
    details, error = subscription_read(
        client.list_subscriptions, root, subscription_id=item.id, is_commit_info_required=True,
    )
    if error:
        state, detail = error
        return summary, dict(credits, state=state, read_error=f"订阅余额明细：{detail}")

    # A promotional line can share the PAYG pricing-model label. That label alone
    # does not establish a paid tenancy or an entitlement after the promotion ends.
    promotions = []
    for detail in details:
        if detail.status != "ACTIVE" or detail.service_name != "Universal Credits":
            continue
        for line in detail.subscribed_services or []:
            promo_sku = getattr(line.product, "part_number", None)
            if line.status != "ACTIVE" or not (promo_sku == "B88385" and line.time_start and line.time_end):
                continue
            if not line.time_start <= now < line.time_end:
                continue
            total = number(line.original_promo_amount)
            remaining = number(line.available_amount)
            code = currency(detail.currency) or currency(item.currency)
            if total is not None and total > 0 and remaining is not None and code:
                promotions.append((remaining, total, code, line.time_end))
    if len(promotions) != 1:
        reason = "ambiguous" if promotions else "balance_not_reported"
        detail = "有多条符合条件的促销余额" if promotions else "未返回完整、有效的促销余额"
        return summary, dict(credits, state=reason, read_error=f"订阅余额明细：{detail}")
    remaining, total, code, expiry = promotions[0]
    return dict(summary, kind="universal_credits_promotion"), dict(
        credits, state="observed", remaining=remaining, total=total, currency=code,
        expires_at=iso(expiry),
    )


def tenancy_scope(config):
    identity = oci.identity.IdentityClient(config, **OPTIONS)
    root = config["tenancy"]
    regions, region_error = attempt(rows, identity.list_region_subscriptions, root)
    home_regions = [entry.region_name for entry in regions or [] if entry.is_home_region]
    compartments, compartment_error = attempt(
        rows, identity.list_compartments, root, compartment_id_in_subtree=True,
        access_level="ANY", lifecycle_state="ACTIVE",
    )
    return (home_regions[0] if len(home_regions) == 1 else None,
            [root] + [entry.id for entry in compartments or []], not compartment_error,
            region_error or ("home_region_not_reported" if len(home_regions) != 1 else None))


def inventory(config, compartments):
    compute = oci.core.ComputeClient(config, **OPTIONS)
    block = oci.core.BlockstorageClient(config, **OPTIONS)

    def collect(method):
        items = {}
        complete = True
        for compartment in compartments:
            found, error = attempt(rows, method, compartment_id=compartment)
            complete = complete and not error
            for item in found or []:
                if item.lifecycle_state != "TERMINATED":
                    items[item.id] = item
        return items, complete

    with ThreadPoolExecutor(max_workers=3) as pool:
        vm_job = pool.submit(collect, compute.list_instances)
        boot_job = pool.submit(collect, block.list_boot_volumes)
        volume_job = pool.submit(collect, block.list_volumes)
        machines, vm_complete = vm_job.result()
        boot, boot_complete = boot_job.result()
        volumes, volume_complete = volume_job.result()
    sizes = [number(item.size_in_gbs) for item in (boot | volumes).values()]
    capacity = math.fsum(size for size in sizes if size is not None)
    capacity_complete = boot_complete and volume_complete and None not in sizes
    return list(machines.values()), vm_complete, capacity, capacity_complete


def usage_rows(config, start, end):
    client = oci.usage_api.UsageapiClient(config, **OPTIONS)
    details = oci.usage_api.models.RequestSummarizedUsagesDetails(
        tenant_id=config["tenancy"], time_usage_started=start, time_usage_ended=end,
        granularity="DAILY", query_type="USAGE_ONLY", is_aggregate_by_time=False,
        group_by=["tenantId", "skuPartNumber", "unit", "region"],
    )
    return rows(client.request_summarized_usages, details)


def meter_buckets(result, tenancy_id, start, end, home):
    meter_data = {key: [] for key, _ in METERS.values()}
    outside = {key: [] for key in A1_REFERENCES}
    invalid = set()
    for entry in result:
        meter = METERS.get(entry.sku_part_number)
        if not meter or entry.is_forecast or entry.tenant_id not in (None, tenancy_id):
            continue
        key, units = meter
        begin, finish = entry.time_usage_started, entry.time_usage_ended
        if begin and finish and (finish <= start or begin >= end):
            continue
        value = number(entry.computed_quantity)
        if (entry.tenant_id != tenancy_id or not begin or not finish
                or not start <= begin < finish <= end or value is None
                or (entry.unit or "").casefold() not in units):
            invalid.add(key)
            continue
        if key in A1_REFERENCES and home != entry.region:
            if home and entry.region:
                outside[key].append((finish, value))
            else:
                invalid.add(key)
            continue
        meter_data[key].append((finish, value))
    return meter_data, outside, invalid


def hours_between(start, end):
    return max(0.0, (end - start).total_seconds() / 3600)


def vm_projection(machines, key, now, end, cutoff, buckets):
    """Continue the current VM configuration after the conservative metering cutoff."""
    active = [vm for vm in machines if vm.shape == "VM.Standard.A1.Flex"
              and vm.lifecycle_state not in {"STOPPED", "TERMINATED"}]
    attr = "ocpus" if key == "a1_ocpu_hours" else "memory_in_gbs"
    rates = [(number(getattr(vm.shape_config, attr, None)), vm.time_created) for vm in active]
    if any(rate is None or created is None for rate, created in rates):
        return None
    posted = math.fsum(value for _, value in buckets)
    stable = math.fsum(value for finish, value in buckets if finish <= cutoff)
    tail = math.fsum(rate * hours_between(max(created, cutoff), now) for rate, created in rates)
    future = math.fsum(rate * hours_between(max(created, now), end) for rate, created in rates)
    return max(posted, stable + tail) + future


def metric(observed, limit, projected, unit, state, source, scope, **metadata):
    risk = limit_risk(observed, limit, projected, state)
    return {
        "observed": round(observed, 6) if observed is not None else None,
        "limit": limit,
        "projected": round(projected, 6) if projected is not None else None,
        "unit": unit, "state": state, "source": source, "scope": scope, "risk": risk,
        **metadata,
    }


def limit_risk(observed, limit, projected, state):
    if observed is not None and observed > limit:
        return "over_limit"
    if projected is not None and projected > limit:
        return "projected_over_limit"
    if max(observed or 0, projected or 0) >= limit * 0.8:
        return "near_limit"
    return "below_reference" if state in {"metered", "observed"} else "unknown"


def allowance(config, vms=None, storage=None, console_plan=None, include_credit=True):
    """Return aggregate allowance status for the status site's owner collector.

    Legacy VM display rows lack the sizes and dates needed for a forecast. Fetch
    the Compute inventory directly. A supplied root storage snapshot is a lower
    bound if the home-region inventory read fails.
    """
    now = dt.datetime.now(dt.timezone.utc)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today.replace(day=1)
    end = (start + dt.timedelta(days=32)).replace(day=1)
    through = min(end, today + dt.timedelta(days=1))
    delay = dt.timedelta(hours=48)
    cutoff = max(start, (now - delay).replace(hour=0, minute=0, second=0, microsecond=0))
    with ThreadPoolExecutor(max_workers=5) as pool:
        scope_job = pool.submit(attempt, tenancy_scope, config)
        usage_job = pool.submit(attempt, usage_rows, config, start, through)
        subscription_job = pool.submit(attempt, subscription_info, config, now) if include_credit else None
        tenancy_job = pool.submit(attempt, tenancy_plan, config)
        plan_job = pool.submit(attempt, billing_plan, config)
        scope, scope_error = scope_job.result()
        home, compartments, compartment_complete, region_error = scope or (None, [], False, scope_error)
        if home:
            snapshot, _ = attempt(inventory, dict(config, region=home), compartments)
        else:
            snapshot = None
        usage_data, usage_error = usage_job.result()
        subscription, credits = {}, None
        if subscription_job:
            subscription_result, subscription_error = subscription_job.result()
            subscription, credits = subscription_result or empty_subscription(subscription_error)
        tenancy = tenancy_job.result()[0] or {}
        direct_plan, plan_error = plan_job.result()
    current_plan = direct_plan
    evidence = "Oracle OSP 计费计划"
    if current_plan is None:
        evidence = "Oracle 控制台 Plan Type（用户核对）"
        if console_plan == "FREE_TIER" or (console_plan == "PAYG" and tenancy.get("paymentModel") in (None,"PAYG")):
            current_plan = console_plan
    paid = current_plan == "PAYG"
    subscription.update(plan=current_plan, planSource=evidence if current_plan else None,
                        ospRead=plan_error or "available", **tenancy,
                        paid_a1_eligibility="paid" if paid else "unverified")

    machines, vm_complete, capacity, capacity_complete = snapshot or ([], False, None, False)
    capacity_complete = compartment_complete and capacity_complete
    if home and home == config.get("region") and not capacity_complete and isinstance(storage, dict):
        root_capacity = number(storage.get("gib"))
        if root_capacity is not None:
            capacity = max(capacity or 0, root_capacity)
    if capacity == 0 and not capacity_complete:
        capacity = None

    buckets, outside, invalid = meter_buckets(usage_data or [], config["tenancy"], start, through, home)
    metrics = {}
    for key, (unit, low_limit, paid_limit) in A1_REFERENCES.items():
        values = buckets[key]
        observed = math.fsum(value for _, value in values) if values else None
        projected = None
        if home and vm_complete and compartment_complete and key not in invalid and not usage_error:
            if values or now - start <= delay:
                projected = vm_projection(machines, key, now, end, cutoff, values)
        state = usage_error or ("partial" if key in invalid else "metered" if values else "no_meter_rows")
        outside_home = math.fsum(value for _, value in outside[key]) if outside[key] else None
        metrics[key] = metric(
            observed, paid_limit if paid else low_limit, projected, unit, state, "OCI Usage API",
            "租户主区域 · 本月 UTC · A1 计费 SKU",
            paid_reference_limit=paid_limit, limit_basis="paid_tenancy" if paid else "conservative_reference",
            paid_reference_risk=limit_risk(observed, paid_limit, projected, state),
            outside_home_observed=outside_home,
            latest_bucket_end=iso(max((finish for finish, _ in values), default=None)),
            projection_basis="当前 A1 VM 配置持续运行；叠加较早已入账用量",
        )

    metrics["block_volume_gb"] = metric(
        capacity, 200, None, "GB", "observed" if capacity_complete else "partial" if capacity is not None else "unavailable",
        "OCI Block Volume API", "租户主区域 · 启动卷和块卷已配置容量",
    )

    outbound = buckets["outbound_gb"]
    observed_outbound = math.fsum(value for _, value in outbound) if outbound else None
    outbound_projection = None
    stable_outbound = [(finish, value) for finish, value in outbound if finish <= cutoff]
    if len({finish for finish, _ in stable_outbound}) >= 3 and "outbound_gb" not in invalid:
        outbound_projection = max(
            observed_outbound, math.fsum(value for _, value in stable_outbound)
            * hours_between(start, end) / hours_between(start, cutoff),
        )
    outbound_state = usage_error or (
        "partial" if "outbound_gb" in invalid else "metered" if outbound else "no_meter_rows"
    )
    metrics["outbound_gb"] = metric(
        observed_outbound, 10000, outbound_projection, "GB", outbound_state, "OCI Usage API",
        "租户 · Zone 1（北美、欧洲、英国） · 本月 UTC",
        latest_bucket_end=iso(max((finish for finish, _ in outbound), default=None)),
        projection_basis="按较早日桶的平均速度延续",
    )

    notes = [
        "用量按 UTC 自然月，Oracle 资料说明 Cost Analysis 最多可延迟 48 小时。最近日桶可能只入账一部分。",
        ("A1 以付费租户每月 3,000 OCPU·h / 18,000 GB·h 作为预警线。额度由符合条件的 A1 使用共享。"
         if paid else "A1 按 1,500 OCPU·h / 9,000 GB·h 作通用参考，付费租户口径为 3,000 / 18,000。"),
        "月底 A1 情景应用当前主区域 VM 配置估算，启动、停机、变配、非 VM 使用和迟到入账可能改变结果。",
        "卷指标为主区域已配置的容量快照。流量为 Zone 1 已入账的计费流量，10 TB 按十进制 10,000 GB 显示。",
    ]
    if subscription.get("ends_at"):
        notes.append("订阅窗口到期及促销余额是独立信息。到期后的套餐、计费与实例可用性需另行确认。")
    if credits and credits.get("read_error"):
        notes.append(f"Oracle OneSubscription 本次读取失败（{credits['read_error']}）。")
    complete = (not usage_error and not invalid and all(buckets.values())
                and not region_error and capacity_complete and vm_complete
                and (credits is None or credits["state"] == "observed"))
    has_data = any(value["observed"] is not None for value in metrics.values()) or subscription.get("state") == "active"
    return {
        "state": "observed" if complete else "partial" if has_data else "unavailable",
        "observed_at": iso(now), "period_start": iso(start), "period_end": iso(end),
        "home_region": home, "subscription": subscription, "credits": credits,
        "usage": {"state": usage_error or ("partial" if invalid else "metered" if any(buckets.values()) else "no_meter_rows"),
                  "query_end": iso(through), "projection_cutoff": iso(cutoff),
                  "possible_delay_hours": 48, "source": "OCI Usage API"},
        "metrics": metrics, "notes": notes, "sources": SOURCES,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", nargs="?", default="DEFAULT")
    parser.add_argument("region", nargs="?", default="us-phoenix-1")
    parser.add_argument("--config-file", default=CONFIG_FILE)
    parser.add_argument("--console-plan", choices=["PAYG","FREE_TIER"])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--credit-only", action="store_true")
    mode.add_argument("--metrics-only", action="store_true")
    args = parser.parse_args()
    try:
        config = oci.config.from_file(args.config_file, args.profile)
        config = dict(config, region=args.region)
        if args.credit_only:
            now = dt.datetime.now(dt.timezone.utc)
            result, error = attempt(subscription_info, config, now)
            subscription, credits = result or empty_subscription(error)
            reason = credits.get("read_error") or (error and "SDK 读取或处理订阅响应失败")
            notes = [f"Oracle OneSubscription 本次读取失败（{reason}）。"] if reason else []
            if subscription["ends_at"]:
                notes.append("订阅窗口到期及促销余额是独立信息。到期后的套餐、计费与实例可用性需另行确认。")
            output = {"observed_at": iso(dt.datetime.now(dt.timezone.utc)),
                      "subscription": subscription, "credits": credits, "metrics": {}, "notes": notes,
                      "sources": SOURCES}
        else:
            output = allowance(config, console_plan=args.console_plan, include_credit=not args.metrics_only)
        print(json.dumps(output, allow_nan=False))
    except Exception:
        parser.exit(1, "OCI allowance could not be collected.\n")
