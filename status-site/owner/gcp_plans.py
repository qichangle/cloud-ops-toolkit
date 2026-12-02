"""Fixed Compute Engine profiles shared by the worker and panel catalog."""

from dataclasses import dataclass
from decimal import Decimal
from types import MappingProxyType


# The legacy catalog and US Free Tier are scoped to these three regions.
REGIONS = {
    "us-west1": "俄勒冈",
    "us-central1": "爱荷华",
    "us-east1": "南卡罗来纳",
}
# Geographic label, N2 standard-2/4 hourly USD, and zonal pd-standard USD/GiB/month.
# https://docs.cloud.google.com/compute/docs/regions-zones
# https://cloud.google.com/products/compute/pricing/general-purpose?hl=en
_INTERNATIONAL_N2_REGIONS = {
    "asia-northeast1": ("日本东京", "0.124588", "0.249176", "0.052"),
    "asia-east1": ("台湾彰化", "0.112452", "0.224904", "0.04"),
    "asia-southeast1": ("新加坡", "0.119806", "0.239612", "0.044"),
    "europe-west2": ("英国伦敦", "0.125124", "0.250248", "0.048"),
}
PLAN_REGIONS = {**REGIONS, **{region: rates[0] for region, rates in _INTERNATIONAL_N2_REGIONS.items()}}
PRICE_NOTE = (
    "Google Cloud 公开按需 USD 价，2026-12-01（北京时间）按地区核对。"
    "计算按运行时间、磁盘按已配置容量和保留时间计费，停机后保留的盘仍计费。"
    "美国指定三区的 e2-micro 运行时间有条件适用免费层，符合条件的标准盘另共享 30 GiB·月。网络另计。"
)
# https://cloud.google.com/products/compute/pricing/general-purpose
# https://cloud.google.com/compute/disks-image-pricing
# Published default on-demand E2 prices for all three regions are identical.
# Keep the exact per-machine rates, including Google’s billing precision.
E2_RATES = {
    "e2-micro": "0.008376428", "e2-small": "0.016752855", "e2-medium": "0.03350571",
    "e2-standard-2": "0.06701142", "e2-standard-4": "0.13402284",
    "e2-highcpu-2": "0.04947024", "e2-highmem-2": "0.09039966",
    "e2-standard-8": "0.26804568", "e2-standard-16": "0.53609136",
    "e2-standard-32": "1.07218272",
    "e2-highcpu-4": "0.09894048", "e2-highcpu-8": "0.19788096",
    "e2-highcpu-16": "0.39576192", "e2-highcpu-32": "0.79152384",
    "e2-highmem-4": "0.18079932", "e2-highmem-8": "0.36159864",
    "e2-highmem-16": "0.72319728",
}
SHARED_BASELINE = {"e2-micro": "0.25", "e2-small": "0.5", "e2-medium": "1"}
PD_STANDARD = "pd-standard"
HYPERDISK = "hyperdisk-balanced"
VPC = SUBNET = "default"


@dataclass(frozen=True)
class Plan:
    machine: str
    zone: str
    vcpus: int
    ram_gib: int
    usd_hour: str
    usd_gib_month: str
    shared: bool = False
    architecture: str = "X86_64"
    disk_type: str = PD_STANDARD
    disk_gib: int = 10
    image_family: str = "debian-12"

    @property
    def id(self):
        return f"gcp-{self.machine}-{self.zone}"

    @property
    def region(self):
        return self.zone.rsplit("-", 1)[0]

    @property
    def series(self):
        return self.machine.split("-", 1)[0]

    @property
    def arm(self):
        return self.architecture == "ARM64"

    @property
    def free_tier(self):
        return self.machine == "e2-micro" and self.region in REGIONS

    @property
    def disk_usd_month(self):
        return self.disk_gib * Decimal(self.usd_gib_month)

    @property
    def label(self):
        return f"{self.machine} · {PLAN_REGIONS[self.region]} · {self.zone}"

    @property
    def specs(self):
        cpu = (f"{self.vcpus} 共享 vCPU（持续 {SHARED_BASELINE[self.machine]}）"
               if self.shared else f"{self.vcpus} 标准 vCPU")
        disk = "Hyperdisk Balanced（NVMe）" if self.arm else "标准持久盘"
        return (
            cpu, f"{self.ram_gib} GiB 内存", self.architecture,
            f"{self.disk_gib} GiB {disk}", "Debian 12", "私有子网 · 无公网 IPv4",
        )

    @property
    def rate(self):
        label = "按需计算" if self.series in {"n2", "n2d", "t2d"} else "计算"
        return f"{label} US${self.usd_hour}/小时"

    @property
    def cost(self):
        disk = f"磁盘 US${self.disk_usd_month:.2f}/月（US${self.usd_gib_month}/GiB·月）"
        if self.arm:
            disk += "，含 3,000 IOPS / 140 MiB/s 基线"
        billing_note = "。e2-micro 符合条件时可共享每月一台的免费运行时长" if self.free_tier else ""
        if self.region in _INTERNATIONAL_N2_REGIONS:
            billing_note = " · 计算和启动盘均按该地区付费费率估算"
        return f"{self.rate} · {disk} · 网络另计{billing_note}。"


def _e2(machine, zone, ram_gib, vcpus=2, *, shared=False):
    return Plan(machine, zone, vcpus, ram_gib, E2_RATES[machine], "0.04", shared=shared)


_PLANS = (
    *(_e2("e2-micro", zone, 1, shared=True) for zone in
      ("us-west1-a", "us-west1-b", "us-west1-c", "us-central1-a", "us-east1-b")),
    _e2("e2-small", "us-west1-a", 2, shared=True),
    _e2("e2-medium", "us-west1-a", 4, shared=True),
    _e2("e2-standard-2", "us-west1-a", 8),
    _e2("e2-standard-4", "us-west1-a", 16, 4),
    _e2("e2-highcpu-2", "us-west1-a", 2),
    _e2("e2-highmem-2", "us-west1-a", 16),
    Plan("c4a-standard-1", "us-central1-a", 1, 4, "0.0449", "0.08",
         architecture="ARM64", disk_type=HYPERDISK, image_family="debian-12-arm64"),
)
PLANS = {plan.id: plan for plan in _PLANS}

# Fixed choices for the detailed browser. The allowlist is independent of the
# live catalog, and the original quick list remains separate.
E2_ZONES = (
    "us-west1-a", "us-west1-b", "us-west1-c",
    "us-central1-a", "us-central1-b", "us-central1-c", "us-central1-f",
    "us-east1-b", "us-east1-c", "us-east1-d",
)
E2_PRESETS = (
    ("e2-micro", 2, 1), ("e2-small", 2, 2), ("e2-medium", 2, 4),
    ("e2-standard-2", 2, 8), ("e2-standard-4", 4, 16), ("e2-standard-8", 8, 32),
    ("e2-highcpu-2", 2, 2), ("e2-highcpu-4", 4, 4), ("e2-highcpu-8", 8, 8),
    ("e2-highmem-2", 2, 16), ("e2-highmem-4", 4, 32), ("e2-highmem-8", 8, 64),
)
E2_SPECS = {
    machine: (cpus, memory * 1024, machine in SHARED_BASELINE)
    for machine, cpus, memory in (
        *E2_PRESETS,
        ("e2-standard-16", 16, 64), ("e2-standard-32", 32, 128),
        ("e2-highcpu-16", 16, 16), ("e2-highcpu-32", 32, 32),
        ("e2-highmem-16", 16, 128),
    )
}
_BROWSER_PLANS = (
    _e2(machine, zone, memory, cpus, shared=machine in SHARED_BASELINE)
    for zone in E2_ZONES
    for machine, cpus, memory in E2_PRESETS
)

# Published Linux on-demand USD rates agree across all three registered regions.
# Each of the ten zones advertises these exact shapes and 10 GiB pd-standard.
# Keep prices in the registry so the queue and worker need no catalog files.
# https://cloud.google.com/products/compute/pricing/general-purpose?hl=en
# https://cloud.google.com/compute/disks-image-pricing
_PAID_CPU_PRESETS = (
    ("n2-standard-2", 2, 8, "0.097118"),
    ("n2-standard-4", 4, 16, "0.194236"),
    ("n2-standard-8", 8, 32, "0.388472"),
    ("n2-highcpu-2", 2, 2, "0.071696"),
    ("n2-highcpu-4", 4, 4, "0.143392"),
    ("n2-highcpu-8", 8, 8, "0.286784"),
    ("n2-highmem-2", 2, 16, "0.131014"),
    ("n2-highmem-4", 4, 32, "0.262028"),
    ("n2-highmem-8", 8, 64, "0.524056"),
    ("n2d-standard-2", 2, 8, "0.084492"),
    ("n2d-standard-4", 4, 16, "0.168984"),
    ("n2d-standard-8", 8, 32, "0.337968"),
    ("n2d-highcpu-2", 2, 2, "0.062376"),
    ("n2d-highcpu-4", 4, 4, "0.124752"),
    ("n2d-highcpu-8", 8, 8, "0.249504"),
    ("n2d-highmem-2", 2, 16, "0.11398"),
    ("n2d-highmem-4", 4, 32, "0.22796"),
    ("n2d-highmem-8", 8, 64, "0.45592"),
    ("t2d-standard-2", 2, 8, "0.084492"),
    ("t2d-standard-4", 4, 16, "0.168984"),
    ("t2d-standard-8", 8, 32, "0.337968"),
)
_PAID_CPU_PLANS = (
    Plan(machine, zone, cpus, memory, hourly, "0.04")
    for zone in E2_ZONES
    for machine, cpus, memory, hourly in _PAID_CPU_PRESETS
)
# Both N2 sizes and the 10 GiB standard boot disk were verified in all listed zones.
_INTERNATIONAL_N2_PLANS = (
    Plan(f"n2-standard-{cpus}", f"{region}-{zone}", cpus, memory, hourly, disk_rate)
    for region, (_, hourly_2, hourly_4, disk_rate) in _INTERNATIONAL_N2_REGIONS.items()
    for zone in ("a", "b", "c")
    for cpus, memory, hourly in ((2, 8, hourly_2), (4, 16, hourly_4))
)
ALL_PLANS = MappingProxyType({
    **{plan.id: plan for plan in (*_BROWSER_PLANS, *_PAID_CPU_PLANS, *_INTERNATIONAL_N2_PLANS)},
    **PLANS,
})


def resolve_plan(plan_id):
    """Resolve an exact fixed plan ID. Browser rows never authorize submissions."""
    return ALL_PLANS.get(plan_id) if isinstance(plan_id, str) else None
