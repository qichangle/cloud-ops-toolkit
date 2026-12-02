"""Explicit Google Cloud credentials for the Phoenix A1 adapter."""

from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import stat


SCOPE = "https://www.googleapis.com/auth/cloud-platform"
TOKEN_URI = "https://oauth2.googleapis.com/token"
PROJECT = re.compile(r"[a-z][a-z0-9-]{4,28}[a-z0-9]")


class AuthorizationRequired(ValueError):
    pass


def configured_project():
    try:
        project = Path("/etc/cloudops-google/project").read_text(encoding="ascii").strip()
    except (OSError, ValueError):
        raise AuthorizationRequired from None
    if not PROJECT.fullmatch(project):
        raise AuthorizationRequired
    return project


def credential_directory(project):
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory or project != configured_project():
        raise AuthorizationRequired
    return Path(directory)


@contextmanager
def open_credential(path):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            metadata = os.fstat(stream.fileno())
            forbidden = 0o037 if metadata.st_uid == 0 else 0o077
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_mode & forbidden
                    or metadata.st_uid not in {0, os.geteuid()} or not 0 < metadata.st_size <= 16384):
                raise AuthorizationRequired
            yield stream
    except OSError:
        raise AuthorizationRequired from None


def service_account_path(directory):
    legacy = directory / "cloud.service-account.json"
    return legacy if os.path.lexists(legacy) else directory / "cloud_service-account.json"


def credentials(project):
    from google.oauth2 import service_account

    path = service_account_path(credential_directory(project))
    try:
        with open_credential(path) as stream:
            info = json.loads(stream.read(16385))
        suffix = f"@{project}.iam.gserviceaccount.com"
        if (not isinstance(info, dict) or info.get("type") != "service_account"
                or info.get("project_id") != project or info.get("token_uri") != TOKEN_URI
                or info.get("universe_domain", "googleapis.com") != "googleapis.com"
                or info.get("client_email") != "cloudops-a1-compute" + suffix):
            raise AuthorizationRequired
        return service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
    except (OSError, ValueError, TypeError, KeyError):
        raise AuthorizationRequired from None


@contextmanager
def session_credentials(project):
    directory = credential_directory(project)
    if os.path.lexists(service_account_path(directory)):
        yield credentials(project), {TOKEN_URI: None}
    else:
        from google_wif import federated_credentials

        with federated_credentials(project, directory) as result:
            yield result


@contextmanager
def session(project):
    from google.auth.exceptions import ClientCertError, RefreshError
    from google.auth.transport.requests import Request
    import requests

    with session_credentials(project) as (auth, endpoints), requests.Session() as http:
        http.trust_env = False
        transport = Request(session=http)

        def refresh(url, method="GET", body=None, headers=None, **_):
            if url not in endpoints:
                raise AuthorizationRequired
            return transport(url, method=method, body=body, headers=headers,
                             timeout=6, allow_redirects=False, cert=endpoints[url])

        try:
            auth.refresh(refresh)
        except ClientCertError:
            raise AuthorizationRequired from None
        except RefreshError as error:
            payload = next((arg for arg in error.args if isinstance(arg, dict)), {})
            if payload.get("error") in {"invalid_grant", "invalid_client", "invalid_scope",
                                       "unauthorized_client", "access_denied", "invalid_request"}:
                raise AuthorizationRequired from None
            raise
        auth.apply(http.headers)
        http.headers["X-Goog-User-Project"] = project
        yield http


def inventory():
    return {"accounts": [{"id": "gcp-main", "type": "gcp", "gcloudOps": True,
                          "project": configured_project()}]}
