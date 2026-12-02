"""Phoenix shape metadata, immutable presets, and public USD list rates."""

from dataclasses import dataclass
from decimal import Decimal

REGION = "us-phoenix-1"
DOMAIN = "PHX-AD-2"
BOOT_GB = 50
BOOT_VPUS_PER_GB = 10
PRICE_DATE = "2026-12-01"
PRICE_SOURCE = "https://apexapps.oracle.com/pls/apex/cetools/api/v1/products/?currencyCode=USD"
SHAPES_SOURCE = "https://docs.oracle.com/en-us/iaas/tools/python/latest/api/core/client/oci.core.ComputeClient.html#oci.core.ComputeClient.list_shapes"
LIMITS_SOURCE = "https://docs.oracle.com/en-us/iaas/Content/General/service-limits/default.htm"
E2_MICRO = "VM.Standard.E2.1.Micro"
A1_FLEX = "VM.Standard.A1.Flex"

# USD PAYG prices verified against the Oracle API. A1 uses the above-allowance tier.
_COMPUTE = {
    A1_FLEX: ("B93297", "0.01", "B93298", "0.0015"),
    "VM.Standard.E3.Flex": ("B92306", "0.025", "B92307", "0.0015"),
    "VM.Standard.E4.Flex": ("B93113", "0.025", "B93114", "0.0015"),
    "VM.Standard.E5.Flex": ("B97384", "0.03", "B97385", "0.002"),
    "VM.Standard.E6.Flex": ("B111129", "0.03", "B111130", "0.002"),
    "VM.Standard.A2.Flex": ("B109529", "0.014", "B109530", "0.002"),
    "VM.Standard3.Flex": ("B94176", "0.04", "B94177", "0.0015"),
    "VM.Optimized3.Flex": ("B93311", "0.054", "B93312", "0.0015"),
}


def _rate():
    return {"currency": "USD", "source": PRICE_SOURCE, "queriedOn": PRICE_DATE}


def boot_pricing():
    monthly = BOOT_GB * (Decimal("0.0255") + BOOT_VPUS_PER_GB * Decimal("0.0017"))
    return {
        **_rate(), "sizeGb": BOOT_GB, "vpusPerGb": BOOT_VPUS_PER_GB,
        "storageSku": "B91961", "performanceSku": "B91962",
        "storagePerGbMonth": 0.0255, "performancePerVpuGbMonth": 0.0017,
        "month": float(monthly), "hour": round(float(monthly / 730), 8),
        "hourBasisHoursPerMonth": 730, "basis": "list_before_free_tier",
    }


def compute_pricing(shape, configuration):
    rates = _COMPUTE.get(shape)
    if rates is None:
        return None
    cpu_sku, cpu_rate, ram_sku, ram_rate = rates
    amount = None
    if configuration is not None:
        cpu, ram = configuration
        amount = Decimal(str(cpu)) * Decimal(cpu_rate) + Decimal(str(ram)) * Decimal(ram_rate)
    return {
        **_rate(), "ocpuSku": cpu_sku, "memorySku": ram_sku,
        "perOcpuHour": float(cpu_rate), "perGbHour": float(ram_rate),
        "hour": float(amount) if amount is not None else None,
        "basis": "above_free_tier" if shape == A1_FLEX else "payg_list",
    }


@dataclass(frozen=True)
class Preset:
    shape: str
    label: str
    architecture: str
    ocpus: int
    memory_gb: int
    quota_family: str
    domain: str = DOMAIN

    @property
    def flex(self):
        return (self.ocpus, self.memory_gb) if self.shape.endswith(".Flex") else ()

    @property
    def limits(self):
        cores = ("compute", self.quota_family + "-core-count", self.ocpus)
        if not self.flex:
            return (cores,)
        return (cores, ("compute", self.quota_family + "-memory-count", self.memory_gb))


# Published plan IDs bind the indicated shape, CPU, memory, AD and 50 GB
# balanced private-network launch. Use a new ID for any new configuration.
LEGACY_IDS = frozenset({"oci-e2-micro-phx-ad2", "oci-a1-flex-phx-ad2"})
FAST_PLANS = {
    "oci-e2-micro-phx-ad2": Preset(E2_MICRO, "E2.1 Micro · 凤凰城 AD2", "x86_64", 1, 1, "standard-e2-micro"),
    "oci-a1-flex-phx-ad2": Preset(A1_FLEX, "A1 Flex · 凤凰城 AD2 · 1 OCPU / 6 GB", "arm64", 1, 6, "standard-a1"),
    "oci-a1-2ocpu-12gb-phx-ad2": Preset(A1_FLEX, "A1 Flex · 凤凰城 AD2 · 2 OCPU / 12 GB", "arm64", 2, 12, "standard-a1"),
    "oci-e4-1ocpu-8gb-phx-ad2": Preset("VM.Standard.E4.Flex", "E4 Flex · 凤凰城 AD2 · 1 OCPU / 8 GB", "x86_64", 1, 8, "standard-e4"),
    "oci-e5-1ocpu-8gb-phx-ad2": Preset("VM.Standard.E5.Flex", "E5 Flex · 凤凰城 AD2 · 1 OCPU / 8 GB", "x86_64", 1, 8, "standard-e5"),
    "oci-e5-2ocpu-16gb-phx-ad2": Preset("VM.Standard.E5.Flex", "E5 Flex · 凤凰城 AD2 · 2 OCPU / 16 GB", "x86_64", 2, 16, "standard-e5"),
}
PLANS = dict(FAST_PLANS)
_EXACT = {(p.shape, p.domain, p.ocpus, p.memory_gb): key for key, p in FAST_PLANS.items()}

# These three families were observed in each listed Phoenix AD. The exact
# capacity, quota, regional subnet and fixed image are verified at preview.
_FAMILIES = (
    ("a1", A1_FLEX, "arm64"),
    ("e4", "VM.Standard.E4.Flex", "x86_64"),
    ("e5", "VM.Standard.E5.Flex", "x86_64"),
)
for family, shape, architecture in _FAMILIES:
    for ad in (1, 2, 3):
        domain = f"PHX-AD-{ad}"
        for ocpus in (1, 2, 4):
            for memory in (6, 8, 16, 24, 32):
                exact = (shape, domain, ocpus, memory)
                if exact in _EXACT:
                    continue
                key = f"oci-{family}-{ocpus}ocpu-{memory}gb-phx-ad{ad}"
                label = f"{family.upper()} Flex · 凤凰城 AD{ad} · {ocpus} OCPU / {memory} GB"
                PLANS[key] = Preset(shape, label, architecture, ocpus, memory, "standard-" + family, domain)
                _EXACT[exact] = key


# Oracle lists these paid x86 families in all three Phoenix ADs, and the
# scoped signer can verify each against the existing x86 platform image.
_E6 = ("e6", "E6 Flex", "VM.Standard.E6.Flex", "standard-e6")
_STANDARD3 = ("standard3", "Standard3 Flex", "VM.Standard3.Flex", "standard3")
_OPTIMIZED3 = ("optimized3", "Optimized3 Flex", "VM.Optimized3.Flex", "optimized3")
_PAID_X86_SIZES = (
    (1, 4), (1, 8), (2, 8), (2, 16), (2, 32),
    (4, 16), (4, 32), (4, 64), (8, 32), (8, 64),
)


def _add_paid_presets(family, name, shape, quota_family, sizes):
    for ad in (1, 2, 3):
        domain = f"PHX-AD-{ad}"
        for ocpus, memory in sizes:
            key = f"oci-{family}-{ocpus}ocpu-{memory}gb-phx-ad{ad}"
            label = f"{name} · 凤凰城 AD{ad} · {ocpus} OCPU / {memory} GB"
            PLANS[key] = Preset(shape, label, "x86_64", ocpus, memory, quota_family, domain)
            _EXACT[shape, domain, ocpus, memory] = key


for family in (_E6, _STANDARD3, _OPTIMIZED3):
    _add_paid_presets(*family, _PAID_X86_SIZES)

# Keep these paid presets within both the Phoenix ListShapes bounds and
# Oracle's regular (non-extended-memory) Flex limits. Capacity and available
# quota for each exact tuple are checked at preview and again at confirmation.
_LARGE_UP_TO_16 = ((8, 128), (16, 128), (16, 256))
_LARGE_UP_TO_32 = _LARGE_UP_TO_16 + ((32, 256), (32, 512))
_LARGE_UP_TO_64 = _LARGE_UP_TO_32 + ((64, 512),)
_E4_E5_SIZES = ((8, 32), (8, 64)) + _LARGE_UP_TO_64
_add_paid_presets("e4", "E4 Flex", "VM.Standard.E4.Flex", "standard-e4", _E4_E5_SIZES)
_add_paid_presets("e5", "E5 Flex", "VM.Standard.E5.Flex", "standard-e5",
                  _E4_E5_SIZES + ((80, 640), (80, 1024)))
_add_paid_presets(*_E6, _LARGE_UP_TO_64)
_add_paid_presets(*_STANDARD3, _LARGE_UP_TO_32)
_add_paid_presets(*_OPTIMIZED3, _LARGE_UP_TO_16)


def supports(shape, availability_domain, ocpus, memory_gb):
    """Return the permanent preset ID for an exact tuple, or None."""
    return _EXACT.get((shape, availability_domain, ocpus, memory_gb))


def _details(plans):
    return {
        key: {
            "id": key, "label": plan.label, "shape": plan.shape, "architecture": plan.architecture,
            "region": REGION, "availabilityDomain": plan.domain, "ocpus": plan.ocpus, "memoryGb": plan.memory_gb,
            "baselineOcpus": 0.125 if plan.shape == E2_MICRO else None,
            "computePricing": compute_pricing(plan.shape, plan.flex),
            "freeTierEligible": plan.shape in {E2_MICRO, A1_FLEX},
            "scope": "dedicated_private_compartment", "confirmationRequired": True,
            "supports": {"exactPreview": True, "fastOption": key in FAST_PLANS, "requiresLiveChecks": True},
        }
        for key, plan in plans.items()
    }


def preset_details():
    """Six fast options for the existing owner-job protocol."""
    return _details(FAST_PLANS)


def all_preset_details():
    """Catalog only; preview an exact plan before presenting confirmation."""
    return _details(PLANS)


def shape_details(shape):
    """Preserve the AD-specific bounds supplied by OCI, including RAM/OCPU."""
    processor = shape.processor_description
    description = (processor or "").lower()
    architecture = None
    if "ampere" in description:
        architecture = "arm64"
    elif any(vendor in description for vendor in ("amd", "intel")):
        architecture = "x86_64"
    cpu, ram = shape.ocpu_options, shape.memory_options
    return {
        "shape": shape.shape, "architecture": architecture, "processor": processor,
        "ocpus": shape.ocpus, "memoryGb": shape.memory_in_gbs, "flexible": shape.is_flexible,
        "ocpuOptions": {"min": cpu.min, "max": cpu.max} if cpu else None,
        "memoryOptions": {
            "minGb": ram.min_in_g_bs, "maxGb": ram.max_in_g_bs,
            "minGbPerOcpu": ram.min_per_ocpu_in_gbs, "maxGbPerOcpu": ram.max_per_ocpu_in_gbs,
        } if ram else None,
        "baselineOcpuUtilizations": shape.baseline_ocpu_utilizations,
        "gpus": shape.gpus,
        "computePricing": compute_pricing(
            shape.shape, (shape.ocpus, shape.memory_in_gbs)
            if shape.ocpus is not None and shape.memory_in_gbs is not None else None),
        "freeTierEligible": True if shape.shape in {E2_MICRO, A1_FLEX} else None,
    }
