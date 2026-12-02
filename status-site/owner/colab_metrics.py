"""Read Colab account telemetry using the installed Colab CLI's auth and client."""
import json
from urllib.parse import urljoin
import webbrowser

from colab_cli.client import TUN_ENDPOINT
from colab_cli.common import State
from colab_cli.consumption import CcuInfo, consumption_user_info_from_tunnel


def read_account():
    client = State().client
    url = urljoin(client.colab_domain, f"{TUN_ENDPOINT}/ccu-info")
    try:
        # The CLI's standard schema ignores the optional per-account eligibility fields.
        raw = client._issue_request(url, schema=dict)
        info = consumption_user_info_from_tunnel(CcuInfo.model_validate(raw))
    except (AttributeError, TypeError, ValueError):
        raw = {}
        info = client.get_consumption_user_info()
    sessions = client.list_assignments()
    return {
        "status": "ok", "balance": info.paid_compute_units_balance,
        "rate": info.consumption_rate_hourly, "active": len(sessions),
        "devices": [assignment.accelerator.value for assignment in sessions],
        "eligibleGpus": raw.get("eligibleGpus"), "eligibleTpus": raw.get("eligibleTpus"),
    }


if __name__ == "__main__":
    # Prevent a periodic metrics query from opening an OAuth tab.
    webbrowser.open = lambda *args, **kwargs: False
    try:
        record = read_account()
    except Exception:
        record = {"status": "unavailable"}
    print(json.dumps(record, allow_nan=False))
