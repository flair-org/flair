import os
import httpx
from ..core.config import load_config
from ..core.session import clear_session, load_session, load_session_raw
from ..core.auth_providers import (
    RefreshTokenRevokedError,
    SshKeyRevokedError,
    get_auth_provider,
    renew_session,
    renew_ssh_session,
    resolve_env_pat_token,
)

_cfg = load_config()


def _base_url() -> str:
    """Resolve API base URL from env or config."""
    return os.environ.get("FLAIR_API_BASE") or _cfg.api_base_url or "http://localhost:2112"


def _get_timeout() -> float:
    """Resolve API request timeout in seconds from env (FLAIR_REQUEST_TIMEOUT / FLAIR_TIMEOUT) or default to 30.0."""
    val = os.environ.get("FLAIR_REQUEST_TIMEOUT") or os.environ.get("FLAIR_TIMEOUT")
    if val:
        try:
            return float(val)
        except ValueError:
            pass
    return 30.0


class FlairAutoRenewAuth(httpx.Auth):
    """Pluggable httpx.Auth handler supporting silent single-retry session renewal
    for SSH (`auth_method == "ssh"`) and Local Credential (`auth_method == "password"`),
    plus reserved future HTTPS PAT (`FLAIR_TOKEN`) headers.

    Strict invariants:
    - Never auto-authenticates when `session.json` is absent (e.g. after `flair auth logout`).
    - Never auto-authenticates expired browser sessions via SSH or password.
    - Retries a mid-flight HTTP 401 at most once, and only when the bound provider supports auto-renewal.
    - If renewal fails with revocation/reuse (401), clears stored session and stops retrying.
    """

    def auth_flow(self, request: httpx.Request):
        pat_token = resolve_env_pat_token()
        if pat_token:
            request.headers["Authorization"] = f"Bearer {pat_token}"
            yield request
            return

        session = load_session(auto_renew=True)
        if session and session.token:
            request.headers["Authorization"] = f"Bearer {session.token}"

        response = yield request

        if response.status_code == 401:
            raw_session = load_session_raw()
            if raw_session and get_auth_provider(raw_session.auth_method).can_auto_renew(raw_session):
                try:
                    if raw_session.auth_method == "ssh":
                        renewed = renew_ssh_session(raw_session)
                    else:
                        renewed = renew_session(raw_session)
                except (SshKeyRevokedError, RefreshTokenRevokedError):
                    clear_session()
                    return
                except Exception:
                    return

                if renewed and renewed.token:
                    request.headers["Authorization"] = f"Bearer {renewed.token}"
                    yield request


def _client_with_auth() -> httpx.Client:
    """Create HTTP client with pluggable authentication headers and silent SSH auto-renewal."""
    headers = {}
    pat_token = resolve_env_pat_token()
    if pat_token:
        headers["Authorization"] = f"Bearer {pat_token}"
    else:
        session = load_session(auto_renew=True)
        if session and session.token:
            headers["Authorization"] = f"Bearer {session.token}"
    return httpx.Client(
        base_url=_base_url(),
        headers=headers,
        auth=FlairAutoRenewAuth(),
        timeout=_get_timeout(),
    )