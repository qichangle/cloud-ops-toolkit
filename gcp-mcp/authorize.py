"""Authorize the project’s two Google Cloud read-only connections."""

import json
import os
from pathlib import Path
import sys
import tempfile


STATE = Path(os.environ.get("CLOUDOPS_GCP_AUTH_DIR", Path.home() / ".config/cloudops/gcp"))
SDK_LIB = Path(os.environ.get("CLOUDOPS_GCLOUD_SDK_LIB", STATE.parent / "google-cloud-sdk/lib"))
SCOPES = (
    "https://www.googleapis.com/auth/compute.readonly",
    "https://www.googleapis.com/auth/cloud-billing.readonly",
)


def authorize():
    client_path = STATE / "oauth-client.json"
    if not client_path.is_file():
        sys.exit("A Google Cloud Desktop OAuth client is required at oauth-client.json.")

    os.environ["CLOUDSDK_CONFIG"] = str(STATE)
    sys.path[:0] = [str(SDK_LIB), str(SDK_LIB / "third_party")]
    from google_auth_oauthlib.flow import InstalledAppFlow

    with client_path.open(encoding="utf-8-sig") as source:
        client_config = json.load(source)
    client = client_config.get("installed")
    if (not isinstance(client, dict)
            or client.get("auth_uri") not in {
                "https://accounts.google.com/o/oauth2/auth",
                "https://accounts.google.com/o/oauth2/v2/auth",
            }
            or client.get("token_uri") != "https://oauth2.googleapis.com/token"
            or not client.get("client_id", "").endswith(".apps.googleusercontent.com")
            or not client.get("client_secret")):
        sys.exit("Use the client JSON exported for a Desktop app in Google Cloud Console.")

    flow = InstalledAppFlow.from_client_config(
        client_config, SCOPES, autogenerate_code_verifier=True
    )
    credentials = flow.run_local_server(
        host="127.0.0.1",
        port=0,
        open_browser=False,
        timeout_seconds=900,
        authorization_prompt_message="{url}",
        success_message="Google returned to this computer. You can close this tab.",
        prompt="consent select_account",
        include_granted_scopes="false",
    )
    granted = set(credentials.granted_scopes or credentials.scopes)
    if granted != set(SCOPES) or not credentials.refresh_token:
        raise RuntimeError("Google did not return both requested read-only scopes and a refresh token.")

    data = json.loads(credentials.to_json(strip=["token", "expiry"]))
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=STATE, prefix="oauth-", suffix=".tmp",
        delete=False,
    ) as output:
        pending = Path(output.name)
        try:
            json.dump(data, output)
            output.close()
            pending.replace(STATE / "application_default_credentials.json")
        finally:
            output.close()
            pending.unlink(missing_ok=True)
    print("Google Cloud read-only authorization saved.", flush=True)


if __name__ == "__main__":
    try:
        authorize()
    except Exception as error:
        # Exceptions from OAuth libraries can contain callback URLs or tokens.
        sys.exit(f"Google authorization did not complete ({type(error).__name__}).")
