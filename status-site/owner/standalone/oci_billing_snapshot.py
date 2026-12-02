"""Publish the tenancy's OCI COST report using the local instance principal."""
import argparse
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from oci_billing_check import IMDS, check_imds
from oci_cost import STATUSES, query_status, report, request_for, utc, valid_cost, window

REGION = "us-phoenix-1"
FILE = "phoenix-oci-billing.json"


def query(start, end):
    import oci

    try:
        if not check_imds():
            return "auth_unavailable", None
        os.environ["OCI_METADATA_BASE_URL"] = IMDS
        bypass = os.environ.get("no_proxy", os.environ.get("NO_PROXY", ""))
        os.environ["NO_PROXY"] = os.environ["no_proxy"] = (bypass + ",169.254.169.254").lstrip(",")
        retries = oci.retry.NoneRetryStrategy()
        signer = oci.auth.signers.InstancePrincipalsSecurityTokenSigner(
            federation_client_retry_strategy=retries, log_requests=False)
        if signer.region != REGION:
            return "auth_unavailable", None
    except Exception:
        return "auth_unavailable", None

    try:
        client = oci.usage_api.UsageapiClient({"region": REGION}, signer=signer,
                                              timeout=(4, 8), retry_strategy=retries)
        request = request_for(oci.usage_api.models.RequestSummarizedUsagesDetails, signer.tenancy_id, start, end)
        return report(client, request, start, end)
    except oci.exceptions.ServiceError as error:
        return query_status(error), None
    except Exception:
        return "query_failed", None


def project(previous, status, cost, checked_at):
    stamp = checked_at.isoformat()
    prior = utc(previous.get("checkedAt")) if previous.get("version") == 1 else None
    if prior and prior > checked_at:
        return previous
    status = status if status in STATUSES else "query_failed"
    current = {**cost, "asOf": stamp} if status == "ok" and cost else None
    if not valid_cost(current):
        if status == "ok":
            status = "invalid_report"
        saved = previous.get("monthCost") if prior else None
        current = saved if valid_cost(saved) and utc(saved["asOf"]) <= prior else None
    return {"version": 1, "status": status, "checkedAt": stamp, "monthCost": current, "credit": None}


def publish(path, value):
    with NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="ascii") as stream:
        temporary = Path(stream.name)
        try:
            json.dump(value, stream, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fchmod(stream.fileno(), 0o640)
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Query and report only status without writing")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    observed = datetime.now(timezone.utc)
    start, end = window(observed)
    with open(os.devnull, "w", encoding="utf-8") as silent, redirect_stdout(silent), redirect_stderr(silent):
        status, cost = query(start, end)
    if not args.check:
        path = Path(os.environ["STATE_DIRECTORY"]) / FILE
        try:
            previous = json.loads(path.read_text(encoding="ascii"))
            if not isinstance(previous, dict):
                previous = {}
        except (FileNotFoundError, ValueError):
            previous = {}
        publish(path, project(previous, status, cost, observed))
    print(json.dumps({"status": status}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        raise SystemExit("OCI billing snapshot could not finish") from None
