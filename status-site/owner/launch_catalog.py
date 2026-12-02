"""Display metadata for the fixed plans available through the owner queue."""

from gcp_plans import PLANS as GCP_PLANS, PRICE_NOTE as GCP_PRICE_NOTE, resolve_plan
from oci_shapes import all_preset_details, boot_pricing, preset_details

# These are nominal accelerator specs. Colab can assign different host sizes.
# https://colab.research.google.com/notebooks/relnotes.ipynb
# https://docs.cloud.google.com/tpu/docs/v6e
COLAB = {
    "cpu": ("CPU", ("标准 CPU 会话",)),
    "t4": ("NVIDIA T4", ("16 GB 显存",)),
    "l4": ("NVIDIA L4", ("24 GB 显存",)),
    "a100": ("NVIDIA A100", ("40 / 80 GB 显存",)),
    "g4": ("G4 · RTX PRO 6000", ("96 GB 显存",)),
    "h100": ("NVIDIA H100", ("80 GB 显存规格参考",)),
    "v5e1": ("TPU v5e-1", ("1 芯片", "16 GB HBM")),
    "v6e1": ("TPU v6e-1", ("1 芯片", "32 GB HBM")),
}

GCP = {
    plan.id: (plan.label, plan.specs, plan.cost) for plan in GCP_PLANS.values()
}

# https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm
# https://www.oracle.com/cloud/price-list/ (B93297 and B93298)
OCI_DETAILS = all_preset_details()


def oci_display(plan):
    price = (plan.get("computePricing") or {}).get("hour")
    cpu = f"{plan['ocpus']} OCPU"
    if plan.get("baselineOcpus"):
        cpu += f"（持续 {plan['baselineOcpus']:g}）"
    specs = (cpu, f"{plan['memoryGb']} GB 内存", plan["architecture"], "50 GB 启动盘", "私有网络")
    rate = (f"计算 US${price:g}/小时" if price is not None
            else "符合 Always Free 条件时计算免费")
    return plan["label"], specs, rate


OCI = {key: oci_display(row) for key, row in preset_details().items()}

CANDIDATES = {
    "colab": {key: (*value, None) for key, value in COLAB.items()},
    "gcp": GCP,
    "oci": OCI,
}
NOTES = {
    "colab": "Colab 按 CU 消耗；单机会话费率与主机规格由分配决定。",
    "gcp": GCP_PRICE_NOTE,
    "oci": "计算为公开 USD 按需价，A1 超出共享免费额度时适用。50 GB 均衡启动盘目录价约 US$2.125/月，符合条件时另享存储免费额度。",
}


def supports(provider, plan_id):
    if provider == "gcp":
        return resolve_plan(plan_id) is not None
    if provider == "oci":
        return plan_id in OCI_DETAILS
    return plan_id in CANDIDATES.get(provider, {})


def presentation(provider, plans=None):
    """Describe selected candidates, or supply a read-only catalog before preview."""
    catalog = CANDIDATES.get(provider, {})
    if plans is None:
        selected = dict.fromkeys(catalog)
    else:
        selected = {
            plan["id"]: (plan["reason"] or None) if plan["status"] != "ready" else None
            for plan in plans if supports(provider, plan["id"])
        }
    choices = {}
    for plan_id, reason in selected.items():
        if provider == "gcp":
            plan = resolve_plan(plan_id)
            label, specs, rate = plan.label, plan.specs, plan.cost
        elif provider == "oci":
            label, specs, rate = oci_display(OCI_DETAILS[plan_id])
        else:
            label, specs, rate = catalog[plan_id]
        choices[plan_id] = {"label": label, "specs": list(specs), "rate": rate, "reason": reason}
        if provider == "gcp":
            choices[plan_id].update(
                computeUsdPerHour=float(plan.usd_hour),
                diskUsdPerMonth=float(plan.disk_usd_month),
                freeTierComputeEligible=plan.free_tier,
            )
        elif provider == "oci":
            details = OCI_DETAILS[plan_id]
            choices[plan_id].update(
                computeUsdPerHour=(details.get("computePricing") or {}).get("hour"),
                diskUsdPerMonth=boot_pricing()["month"],
                freeTierComputeEligible=details["freeTierEligible"],
            )
    return {"note": NOTES[provider], "plans": choices} if choices else None
