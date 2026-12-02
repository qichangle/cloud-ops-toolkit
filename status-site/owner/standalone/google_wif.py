"""X.509 Workload Identity Federation for the dedicated Phoenix A1 principal."""

from contextlib import contextmanager
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory

from google_auth import AuthorizationRequired, SCOPE, open_credential


POOL = "cloudops-phx-a1"
PROVIDER = "a1-x509"
STS = "https://sts.mtls.googleapis.com/v1/token"
SUBJECT_TOKEN_TYPE = "urn:ietf:params:oauth:token-type:mtls"


@contextmanager
def federated_credentials(project, directory):
    from google.auth import identity_pool

    # LoadCredential=cloud:<directory> prefixes each filename with "cloud_".
    pem = directory / "cloud_wif-client.pem"
    with open_credential(directory / "cloud_wif-project-number") as stream:
        project_number = stream.read(64).strip()
        if stream.read(1) or not re.fullmatch(rb"[1-9][0-9]{0,19}", project_number):
            raise AuthorizationRequired
    with open_credential(pem):
        # systemd supplies immutable copies to each unit for its lifetime.
        pass

    audience = (f"//iam.googleapis.com/projects/{project_number.decode('ascii')}"
                f"/locations/global/workloadIdentityPools/{POOL}/providers/{PROVIDER}")
    principal = f"cloudops-a1-compute@{project}.iam.gserviceaccount.com"
    impersonation = (f"https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
                     f"{principal}:generateAccessToken")
    pem_path = str(pem)
    # The SDK needs an absolute certificate config path. This file contains paths only.
    with TemporaryDirectory(prefix="cloudops-google-wif-") as tmp:
        config = Path(tmp) / "certificate_config.json"
        config.write_text(json.dumps({"cert_configs": {"workload": {
            "cert_path": pem_path, "key_path": pem_path,
        }}}), encoding="ascii")
        auth = identity_pool.Credentials(
            audience=audience, subject_token_type=SUBJECT_TOKEN_TYPE, token_url=STS,
            service_account_impersonation_url=impersonation, scopes=[SCOPE],
            credential_source={"certificate": {"certificate_config_location": str(config)}},
        )
        yield auth, {STS: (pem_path, pem_path), impersonation: None}
