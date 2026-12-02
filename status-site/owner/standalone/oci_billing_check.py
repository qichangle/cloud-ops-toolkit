"""Manually check OCI instance-principal billing access and emit only stage outcomes."""

import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import json
import logging
import os
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


IMDS = "http://169.254.169.254/opc/v2"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def check_imds():
    opener = build_opener(ProxyHandler({}), NoRedirect())
    request = Request(IMDS + "/instance/region", headers={"Authorization": "Bearer Oracle"})
    with opener.open(request, timeout=3) as response:
        return response.status == 200 and bool(response.read(1))


def access_error(error):
    code = getattr(error, "code", None)
    if code == "NotAuthorizedOrNotFound":
        return "not_authorized_or_not_found"
    if error.status == 401:
        return "authentication_failed"
    if error.status == 403:
        return "not_authorized"
    return "request_failed"


def check(result, usage):
    try:
        result["imdsV2"] = "ok" if check_imds() else "unavailable"
    except HTTPError as error:
        result["imdsV2"] = "not_authorized" if error.code in (401, 403) else "unavailable"
    except OSError:
        result["imdsV2"] = "unavailable"
    if result["imdsV2"] != "ok" or not usage:
        return

    try:
        import oci
        from oci.usage_api import UsageapiClient
        from oci.usage_api.models import RequestSummarizedUsagesDetails
    except ImportError:
        result["federation"] = "sdk_unavailable"
        return

    # The SDK reads its credentials from A1 IMDS. Keep IMDS on the link-local path even when a proxy is configured.
    os.environ["OCI_METADATA_BASE_URL"] = IMDS
    no_proxy = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = (no_proxy + ",169.254.169.254").lstrip(",")
    retries = oci.retry.NoneRetryStrategy()
    try:
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner(
            federation_client_retry_strategy=retries, log_requests=False)
    except oci.exceptions.ServiceError as error:
        result["federation"] = access_error(error)
        return
    except Exception:
        result["federation"] = "request_failed"
        return

    result["federation"] = "ok"
    end = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    try:
        client = UsageapiClient({"region": signer.region}, signer=signer, timeout=(4, 8), retry_strategy=retries)
        query = RequestSummarizedUsagesDetails(tenant_id=signer.tenancy_id, time_usage_started=end - timedelta(days=1),
                                              time_usage_ended=end, granularity="DAILY", query_type="COST")
        result["usageCost"] = "ok" if client.request_summarized_usages(query, limit=1).status == 200 else "request_failed"
    except oci.exceptions.ServiceError as error:
        result["usageCost"] = access_error(error)
    except Exception:
        result["usageCost"] = "request_failed"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usage", action="store_true", help="Also check federation and the read-only Usage API")
    args = parser.parse_args()
    result = {"imdsV2": "not_checked", "federation": "not_checked", "usageCost": "not_checked"}
    logging.disable(logging.CRITICAL)
    try:
        with open(os.devnull, "w", encoding="utf-8") as silent, redirect_stdout(silent), redirect_stderr(silent):
            check(result, args.usage)
    except Exception:
        return 1
    print(json.dumps(result, separators=(",", ":")))
    return 0 if result["usageCost" if args.usage else "imdsV2"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
