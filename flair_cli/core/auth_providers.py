"""
Pluggable CLI authentication providers:
- SSH Key Challenge-Response (`auth_method == "ssh"`)
- Local Credential username/email + password with rotating Refresh Tokens (`auth_method == "password"`)
- Browser OAuth / Wallet / Local callback (`auth_method == "browser"`)
- Reserved HTTPS Personal Access Token seam (`auth_method == "pat"`, `FLAIR_TOKEN=flair_pat_...`)

Domain Separation Contract (`flair-ssh-auth-v1`):
Each machine uses one unified `ssh-ed25519` SSH Auth Key for both CLI
authentication and commit signing. To guarantee an authentication signature can
never be replayed as a commit signature (or vice versa), SSH Auth Challenges
MUST be signed over the exact newline-delimited payload prefixed with
`flair-ssh-auth-v1` (distinct from canonical JSON commit payloads):

    flair-ssh-auth-v1
    challengeId:<uuid>
    fingerprint:<SHA256:...>
    nonce:<hex>
    issuedAt:<iso-utc>
    expiresAt:<iso-utc>
    audience:flairhub-cli
"""
from __future__ import annotations

import base64
import hashlib
import os
import sys
from pathlib import Path
from typing import Optional, Protocol

import httpx
import typer
from rich.console import Console

from . import config as config_mod
from . import session as session_mod
from . import ssh as ssh_mod

console = Console()

SSH_AUTH_PAYLOAD_PREFIX = "flair-ssh-auth-v1"
SSH_AUTH_AUDIENCE = "flairhub-cli"
FLAIR_PAT_PREFIX = "flair_pat_"


class SshAuthError(RuntimeError):
    """Base error for CLI SSH challenge-response authentication failures."""


class SshKeyNotFoundError(SshAuthError):
    """Raised when no Flair SSH Auth Key exists at the resolved path."""


class SshKeyRevokedError(SshAuthError):
    """Raised when the backend rejects the SSH key (unregistered or revoked, HTTP 401)."""


class SshKeyPassphraseRequiredError(SshAuthError):
    """Raised when an encrypted SSH key cannot be unlocked in a non-interactive shell."""


class PasswordAuthError(RuntimeError):
    """Base error for Local Credential (username/email + password) authentication failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "LOCAL_AUTH_ERROR",
        retry_after_seconds: Optional[int] = None,
    ):
        super().__init__(message)
        self.code = code
        self.retry_after_seconds = retry_after_seconds


class InvalidCredentialsError(PasswordAuthError):
    """Raised when username/email or password is rejected (HTTP 401 INVALID_CREDENTIALS)."""

    def __init__(self, message: str = "Invalid username/email or password."):
        super().__init__(message, code="INVALID_CREDENTIALS")


class EmailNotVerifiedError(PasswordAuthError):
    """Raised when the account's email address has not been verified yet (HTTP 403 EMAIL_NOT_VERIFIED)."""

    def __init__(self, message: str = "Please verify your email address before signing in."):
        super().__init__(message, code="EMAIL_NOT_VERIFIED")


class AccountLockedError(PasswordAuthError):
    """Raised when the account is temporarily locked due to repeated failed sign-in attempts (HTTP 423)."""

    def __init__(
        self,
        message: str = "Account is temporarily locked due to too many failed sign-in attempts.",
        *,
        retry_after_seconds: Optional[int] = None,
    ):
        super().__init__(message, code="ACCOUNT_LOCKED", retry_after_seconds=retry_after_seconds)


class RateLimitedError(PasswordAuthError):
    """Raised when the backend rate-limits authentication requests (HTTP 429)."""

    def __init__(
        self,
        message: str = "Too many authentication attempts. Please wait and try again.",
        *,
        retry_after_seconds: Optional[int] = None,
    ):
        super().__init__(message, code="RATE_LIMITED", retry_after_seconds=retry_after_seconds)


class RefreshTokenRevokedError(PasswordAuthError):
    """Raised when a single-use Refresh Token is expired, revoked, or triggered reuse detection."""

    def __init__(
        self,
        message: str = "Refresh token is invalid or expired. Please sign in again.",
        *,
        code: str = "INVALID_REFRESH_TOKEN",
        reused: bool = False,
    ):
        super().__init__(message, code=code)
        self.reused = reused


class AuthProvider(Protocol):
    """Common credential provider seam for CLI authentication methods."""

    name: str

    def can_auto_renew(self, current: Optional[session_mod.Session]) -> bool: ...

    def renew(self, current: session_mod.Session) -> Optional[session_mod.Session]: ...


def _resolve_api_base_url(base_url: Optional[str] = None) -> str:
    if base_url:
        return base_url.rstrip("/")
    env_url = os.environ.get("FLAIR_API_BASE")
    if env_url:
        return env_url.rstrip("/")
    cfg = config_mod.load_config()
    return (cfg.api_base_url or "http://localhost:2112").rstrip("/")


def _resolve_timeout() -> float:
    val = os.environ.get("FLAIR_REQUEST_TIMEOUT") or os.environ.get("FLAIR_TIMEOUT")
    if val:
        try:
            return float(val)
        except ValueError:
            pass
    return 15.0


def normalize_ssh_fingerprint(fingerprint: str) -> str:
    """Normalize an SSH fingerprint to bare `SHA256:<digest>` (without `ssh:` prefix)."""
    clean = fingerprint.strip()
    if clean.lower().startswith("ssh:"):
        clean = clean[4:].strip()
    return clean.rstrip("=")


def build_ssh_auth_challenge_payload(
    challenge_id: str,
    fingerprint: str,
    nonce: str,
    issued_at: str,
    expires_at: str,
    audience: str = SSH_AUTH_AUDIENCE,
) -> str:
    """Construct the exact canonical `flair-ssh-auth-v1` challenge payload."""
    return "\n".join(
        [
            SSH_AUTH_PAYLOAD_PREFIX,
            f"challengeId:{challenge_id}",
            f"fingerprint:{fingerprint}",
            f"nonce:{nonce}",
            f"issuedAt:{issued_at}",
            f"expiresAt:{expires_at}",
            f"audience:{audience}",
        ]
    )


def _compute_agent_key_fingerprint(public_blob: bytes) -> str:
    digest = base64.b64encode(hashlib.sha256(public_blob).digest()).decode("ascii").rstrip("=")
    return f"SHA256:{digest}"


def _extract_raw_ed25519_sig_from_ssh_message(signature_message) -> bytes:
    from paramiko.message import Message

    parsed = Message(signature_message.asbytes())
    _sig_type = parsed.get_text()
    return parsed.get_string()


def _try_sign_with_ssh_agent(expected_fingerprint: str, payload_bytes: bytes) -> Optional[str]:
    """Attempt to sign `payload_bytes` using the exact target key in `ssh-agent`."""
    try:
        from paramiko.agent import Agent

        agent = Agent()
        target_fp = normalize_ssh_fingerprint(expected_fingerprint)
        for agent_key in agent.get_keys():
            fp = _compute_agent_key_fingerprint(agent_key.asbytes())
            if normalize_ssh_fingerprint(fp) == target_fp:
                sig_msg = agent_key.sign_ssh_data(payload_bytes)
                raw_sig = _extract_raw_ed25519_sig_from_ssh_message(sig_msg)
                return raw_sig.hex()
    except Exception:
        return None
    return None


def _is_interactive_tty(interactive: Optional[bool] = None) -> bool:
    if interactive is not None:
        return interactive
    try:
        return bool(sys.stdin and sys.stdin.isatty())
    except Exception:
        return False


def sign_ssh_auth_challenge(
    payload: str,
    key_path: Path,
    expected_fingerprint: str,
    interactive: Optional[bool] = None,
) -> str:
    """Sign a verified `flair-ssh-auth-v1` challenge payload and return the 128-char hex signature.

    Resolution order:
    1. Exact fingerprint match inside `ssh-agent` (never guesses unrelated keys).
    2. Private key file on disk (`key_path`):
       - Unencrypted keys sign silently.
       - Encrypted keys prompt once in an interactive TTY with a `flair auth ssh env` tip.
       - Encrypted keys in a non-interactive shell fail fast with actionable guidance.
    """
    if not payload.startswith(f"{SSH_AUTH_PAYLOAD_PREFIX}\n"):
        raise SshAuthError(
            f"Refusing to sign challenge without '{SSH_AUTH_PAYLOAD_PREFIX}' domain-separation prefix."
        )

    payload_bytes = payload.encode("utf-8")

    # 1. Agent-first by exact fingerprint
    agent_sig = _try_sign_with_ssh_agent(expected_fingerprint, payload_bytes)
    if agent_sig:
        return agent_sig

    # 2. Disk fallback
    if not key_path.exists():
        raise SshKeyNotFoundError(
            f"SSH private key not found at {key_path} and key {expected_fingerprint} is not loaded in ssh-agent."
        )

    from cryptography.hazmat.primitives import serialization

    key_bytes = key_path.read_bytes()
    private_key = None
    try:
        private_key = serialization.load_ssh_private_key(key_bytes, password=None)
    except (TypeError, ValueError) as exc:
        err_lower = str(exc).lower()
        is_encrypted = isinstance(exc, TypeError) or "password" in err_lower or "encrypt" in err_lower
        if not is_encrypted:
            raise SshAuthError(f"Could not load SSH private key at {key_path}: {exc}") from exc

        # Key is encrypted with a passphrase
        if not _is_interactive_tty(interactive):
            raise SshKeyPassphraseRequiredError(
                f"SSH key {key_path} is passphrase-protected and cannot prompt in a non-interactive shell. "
                "Load it into ssh-agent ('flair auth ssh env') or generate an unencrypted machine key ('flair auth ssh keygen --no-passphrase')."
            ) from exc
        passphrase = typer.prompt(f"Enter passphrase for SSH key {key_path}", hide_input=True)
        try:
            private_key = serialization.load_ssh_private_key(
                key_bytes,
                password=passphrase.encode("utf-8"),
            )
        except ValueError as pass_exc:
            raise SshAuthError("Incorrect SSH key passphrase.") from pass_exc
        console.print(
            "[dim]Tip: run 'flair auth ssh env' to load your key into ssh-agent and avoid passphrase prompts.[/dim]"
        )

    raw_signature = private_key.sign(payload_bytes)
    return raw_signature.hex()


def authenticate_with_ssh_key(
    key_path: Optional[Path] = None,
    base_url: Optional[str] = None,
    interactive: Optional[bool] = None,
    save: bool = True,
) -> session_mod.Session:
    """Execute the 2-step SSH Key Challenge-Response flow and mint a short-lived Session Token."""
    cfg = config_mod.load_config()
    resolved_path = key_path if key_path is not None else config_mod.resolve_ssh_key_path(cfg=cfg)
    if not resolved_path.exists() and not Path(f"{resolved_path}.pub").exists():
        raise SshKeyNotFoundError(f"No Flair SSH Auth Key found at {resolved_path}.")

    try:
        _pub_key, ssh_principal = ssh_mod.read_public_key_and_fingerprint(resolved_path)
    except Exception as exc:
        raise SshAuthError(f"Could not read SSH public key for {resolved_path}: {exc}") from exc

    bare_fp = normalize_ssh_fingerprint(ssh_principal)
    api_base = _resolve_api_base_url(base_url)
    timeout = _resolve_timeout()

    with httpx.Client(base_url=api_base, timeout=timeout) as client:
        # Step 1: Request single-use challenge
        challenge_resp = client.post("/auth/ssh/challenge", json={"fingerprint": bare_fp})
        if challenge_resp.status_code == 401:
            detail = _extract_error_message(challenge_resp) or "SSH key is not registered on FlairHub."
            raise SshKeyRevokedError(detail)
        challenge_resp.raise_for_status()
        challenge_body = challenge_resp.json()
        challenge_data = challenge_body.get("data") if isinstance(challenge_body, dict) else None
        if not isinstance(challenge_data, dict):
            raise SshAuthError("Malformed SSH challenge response from FlairHub backend.")

        challenge_id = str(challenge_data.get("challengeId") or "")
        server_fp = normalize_ssh_fingerprint(str(challenge_data.get("fingerprint") or ""))
        nonce = str(challenge_data.get("nonce") or "")
        issued_at = str(challenge_data.get("issuedAt") or "")
        expires_at = str(challenge_data.get("expiresAt") or "")
        audience = str(challenge_data.get("audience") or SSH_AUTH_AUDIENCE)
        server_payload = str(challenge_data.get("payload") or "")

        if not challenge_id or not nonce or server_fp != bare_fp or audience != SSH_AUTH_AUDIENCE:
            raise SshAuthError("SSH challenge fields failed client-side integrity verification.")

        expected_payload = build_ssh_auth_challenge_payload(
            challenge_id=challenge_id,
            fingerprint=bare_fp,
            nonce=nonce,
            issued_at=issued_at,
            expires_at=expires_at,
            audience=SSH_AUTH_AUDIENCE,
        )
        if server_payload != expected_payload:
            raise SshAuthError(
                "Backend returned a non-canonical SSH challenge payload; refusing to sign."
            )

        # Step 2: Sign verified domain-separated payload
        signature_hex = sign_ssh_auth_challenge(
            payload=expected_payload,
            key_path=resolved_path,
            expected_fingerprint=bare_fp,
            interactive=interactive,
        )

        # Step 3: Verify signature and receive canonical short-lived Session Token
        verify_resp = client.post(
            "/auth/ssh/verify",
            json={
                "challengeId": challenge_id,
                "fingerprint": bare_fp,
                "signature": signature_hex,
            },
        )
        if verify_resp.status_code == 401:
            detail = _extract_error_message(verify_resp) or "SSH authentication rejected by FlairHub."
            raise SshKeyRevokedError(detail)
        verify_resp.raise_for_status()
        verify_body = verify_resp.json()
        verify_data = verify_body.get("data") if isinstance(verify_body, dict) else None
        if not isinstance(verify_data, dict) or not verify_data.get("sessionToken"):
            raise SshAuthError("Malformed SSH verify response from FlairHub backend.")

    token = str(verify_data["sessionToken"])
    principal = verify_data.get("principal")
    wallet_address = verify_data.get("walletAddress")
    ssh_fingerprint = verify_data.get("sshFingerprint") or ssh_principal

    fallback_minutes = config_mod.get_fallback_cli_ssh_session_timeout_minutes(cfg)
    expires_dt, _ = session_mod.resolve_session_expiry(
        token,
        fallback_minutes=fallback_minutes,
        auth_method="ssh",
    )
    expires_at_iso = session_mod.format_utc_iso(expires_dt)

    new_session = session_mod.Session(
        token=token,
        principal=principal,
        wallet_address=wallet_address,
        expires_at=expires_at_iso,
        auth_method="ssh",
        ssh_fingerprint=ssh_fingerprint,
        key_path=str(resolved_path),
    )
    if save:
        session_mod.save_session(new_session)
    return new_session


def _extract_error_details(response: httpx.Response) -> tuple[Optional[str], Optional[str], Optional[int]]:
    """Extract (code, message, retry_after_seconds) from a backend JSON error response."""
    code: Optional[str] = None
    message: Optional[str] = None
    retry_after: Optional[int] = None

    try:
        data = response.json()
        if isinstance(data, dict):
            raw_code = data.get("code")
            err = data.get("error")
            if isinstance(err, dict):
                code = str(err.get("code") or raw_code or "") or None
                message = err.get("message")
            elif isinstance(err, str):
                code = str(raw_code or "") or None
                message = err
            else:
                code = str(raw_code or "") or None
                message = data.get("message")

            raw_retry = data.get("retryAfterSeconds")
            if isinstance(raw_retry, (int, float)) and raw_retry > 0:
                retry_after = int(raw_retry)
    except Exception:
        pass

    if retry_after is None:
        header_retry = response.headers.get("Retry-After")
        if header_retry and header_retry.strip().isdigit():
            parsed = int(header_retry.strip())
            if parsed > 0:
                retry_after = parsed

    return code, message, retry_after


def _extract_error_message(response: httpx.Response) -> Optional[str]:
    _code, message, _retry = _extract_error_details(response)
    return message


def _build_password_session_from_response(
    data: dict,
    cfg: config_mod.FlairConfig,
) -> session_mod.Session:
    token = str(data.get("sessionToken") or "").strip()
    if not token:
        raise PasswordAuthError(
            "Malformed authentication response from FlairHub backend (missing sessionToken).",
            code="MALFORMED_RESPONSE",
        )

    refresh_token = data.get("refreshToken")
    refresh_expires_at = data.get("refreshExpiresAt")
    principal = data.get("principal")
    wallet_address = data.get("walletAddress")
    user_obj = data.get("user") if isinstance(data.get("user"), dict) else {}
    username = user_obj.get("username") if isinstance(user_obj, dict) else None
    email = user_obj.get("email") if isinstance(user_obj, dict) else None

    fallback_minutes = config_mod.get_fallback_cli_password_session_timeout_minutes(cfg)
    expires_dt, _ = session_mod.resolve_session_expiry(
        token,
        fallback_minutes=fallback_minutes,
        auth_method="password",
    )
    expires_at_iso = session_mod.format_utc_iso(expires_dt)

    return session_mod.Session(
        token=token,
        principal=principal,
        wallet_address=wallet_address,
        expires_at=expires_at_iso,
        auth_method="password",
        refresh_token=str(refresh_token) if refresh_token else None,
        refresh_expires_at=str(refresh_expires_at) if refresh_expires_at else None,
        username=str(username) if username else None,
        email=str(email) if email else None,
    )


def authenticate_with_password(
    identifier: str,
    password: str,
    base_url: Optional[str] = None,
    save: bool = True,
) -> session_mod.Session:
    """Authenticate via Local Credential (`POST /auth/signin/password`) and save rotating Refresh Token."""
    clean_identifier = (identifier or "").strip()
    if not clean_identifier or not password:
        raise PasswordAuthError(
            "Username (or email) and password are required.",
            code="CREDENTIALS_REQUIRED",
        )

    cfg = config_mod.load_config()
    api_base = _resolve_api_base_url(base_url)
    timeout = _resolve_timeout()

    with httpx.Client(base_url=api_base, timeout=timeout) as client:
        resp = client.post(
            "/auth/signin/password",
            json={"identifier": clean_identifier, "password": password},
        )

        if resp.status_code == 401:
            code, detail, _ = _extract_error_details(resp)
            raise InvalidCredentialsError(detail or "Invalid username/email or password.")
        if resp.status_code == 403:
            code, detail, _ = _extract_error_details(resp)
            if code == "EMAIL_NOT_VERIFIED":
                raise EmailNotVerifiedError(detail or "Please verify your email address before signing in.")
            raise PasswordAuthError(
                detail or "Sign-in forbidden.",
                code=code or "FORBIDDEN",
            )
        if resp.status_code == 423:
            _code, detail, retry_after = _extract_error_details(resp)
            raise AccountLockedError(
                detail or "Account is temporarily locked due to too many failed sign-in attempts.",
                retry_after_seconds=retry_after,
            )
        if resp.status_code == 429:
            _code, detail, retry_after = _extract_error_details(resp)
            raise RateLimitedError(
                detail or "Too many sign-in attempts. Please wait a minute and try again.",
                retry_after_seconds=retry_after,
            )
        if resp.status_code == 400:
            code, detail, _ = _extract_error_details(resp)
            raise PasswordAuthError(
                detail or "Invalid sign-in request.",
                code=code or "BAD_REQUEST",
            )

        resp.raise_for_status()
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            raise PasswordAuthError(
                "Malformed sign-in response from FlairHub backend.",
                code="MALFORMED_RESPONSE",
            )

    new_session = _build_password_session_from_response(data, cfg)
    if save:
        session_mod.save_session(new_session)
    return new_session


def refresh_password_session(
    current: session_mod.Session,
    base_url: Optional[str] = None,
    save: bool = True,
) -> session_mod.Session:
    """Rotate a single-use Refresh Token (`POST /auth/refresh`) under an inter-process lock.

    Re-reads the latest stored session after acquiring the lock so concurrent CLI
    commands reuse an already-rotated token instead of tripping backend
    REFRESH_TOKEN_REUSED family revocation.
    """
    cfg = config_mod.load_config()
    api_base = _resolve_api_base_url(base_url)
    timeout = _resolve_timeout()

    with session_mod.session_refresh_lock():
        latest = session_mod.load_session_raw()
        if latest is not None and latest.auth_method == "password":
            # If another concurrent process already rotated while we waited for the lock,
            # adopt its freshly issued Session Token without re-sending the stale Refresh Token.
            if latest.token != current.token:
                expired, canonical_exp = session_mod._is_session_token_expired(latest)
                if not expired:
                    if canonical_exp:
                        latest.expires_at = canonical_exp
                    return latest
            active_refresh = latest.refresh_token
        else:
            active_refresh = current.refresh_token

        if not active_refresh:
            session_mod.clear_session()
            raise RefreshTokenRevokedError(
                "No refresh token available. Please sign in again.",
                code="REFRESH_TOKEN_REQUIRED",
                reused=False,
            )

        with httpx.Client(base_url=api_base, timeout=timeout) as client:
            resp = client.post("/auth/refresh", json={"refreshToken": active_refresh})

        if resp.status_code == 401:
            code, detail, _ = _extract_error_details(resp)
            err_code = code or "INVALID_REFRESH_TOKEN"
            reused = err_code == "REFRESH_TOKEN_REUSED"
            session_mod.clear_session()
            raise RefreshTokenRevokedError(
                detail or (
                    "Refresh token reuse detected. Session family revoked; please sign in again."
                    if reused
                    else "Refresh token is invalid or expired. Please sign in again."
                ),
                code=err_code,
                reused=reused,
            )
        if resp.status_code == 429:
            _code, detail, retry_after = _extract_error_details(resp)
            raise RateLimitedError(
                detail or "Too many token refresh requests. Please slow down.",
                retry_after_seconds=retry_after,
            )

        resp.raise_for_status()
        body = resp.json()
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            raise PasswordAuthError(
                "Malformed refresh response from FlairHub backend.",
                code="MALFORMED_RESPONSE",
            )

        rotated = _build_password_session_from_response(data, cfg)
        if save:
            session_mod.save_session(rotated)
        return rotated


def revoke_password_session(
    refresh_token: str,
    base_url: Optional[str] = None,
    timeout: float = 5.0,
) -> bool:
    """Best-effort server-side revocation of ONLY this device's Refresh Token family (`POST /auth/logout`)."""
    if not refresh_token:
        return True
    api_base = _resolve_api_base_url(base_url)
    try:
        with httpx.Client(base_url=api_base, timeout=timeout) as client:
            resp = client.post("/auth/logout", json={"refreshToken": refresh_token})
            return 200 <= resp.status_code < 300
    except Exception:
        return False


class BrowserAuthProvider:
    name = "browser"

    def can_auto_renew(self, current: Optional[session_mod.Session]) -> bool:
        return False

    def renew(self, current: session_mod.Session) -> Optional[session_mod.Session]:
        return None


class SshAuthProvider:
    name = "ssh"

    def can_auto_renew(self, current: Optional[session_mod.Session]) -> bool:
        # Strict invariant: NEVER auto-renew unless session.json explicitly binds auth_method == "ssh".
        return bool(current is not None and current.auth_method == "ssh")

    def renew(self, current: session_mod.Session) -> Optional[session_mod.Session]:
        if not self.can_auto_renew(current):
            return None
        key_path = Path(current.key_path).expanduser() if current.key_path else None
        return authenticate_with_ssh_key(key_path=key_path, save=True)


class PasswordAuthProvider:
    name = "password"

    def can_auto_renew(self, current: Optional[session_mod.Session]) -> bool:
        return bool(
            current is not None
            and current.auth_method == "password"
            and session_mod.is_refresh_token_valid(current)
        )

    def renew(self, current: session_mod.Session) -> Optional[session_mod.Session]:
        if not self.can_auto_renew(current):
            return None
        return refresh_password_session(current, save=True)


class PatAuthProvider:
    """Extension seam for future HTTPS Personal Access Tokens (`flair_pat_...`)."""

    name = "pat"

    def can_auto_renew(self, current: Optional[session_mod.Session]) -> bool:
        return False

    def renew(self, current: session_mod.Session) -> Optional[session_mod.Session]:
        return None


AUTH_PROVIDERS: dict[str, AuthProvider] = {
    "browser": BrowserAuthProvider(),
    "ssh": SshAuthProvider(),
    "password": PasswordAuthProvider(),
    "pat": PatAuthProvider(),
}


def get_auth_provider(auth_method: Optional[str]) -> AuthProvider:
    return AUTH_PROVIDERS.get((auth_method or "browser").lower(), AUTH_PROVIDERS["browser"])


def renew_session(current: session_mod.Session) -> Optional[session_mod.Session]:
    """Attempt silent renewal via the session's bound AuthProvider (`ssh` or `password`)."""
    provider = get_auth_provider(current.auth_method)
    if not provider.can_auto_renew(current):
        return None
    return provider.renew(current)


def renew_ssh_session(current: session_mod.Session) -> Optional[session_mod.Session]:
    """Attempt silent renewal for an SSH-bound Session; raises SshKeyRevokedError if revoked."""
    return renew_session(current)


def resolve_env_pat_token() -> Optional[str]:
    """Reserved future PAT hook: returns a `flair_pat_...` token from FLAIR_TOKEN when enabled."""
    raw = (os.environ.get("FLAIR_TOKEN") or "").strip()
    if raw.startswith(FLAIR_PAT_PREFIX):
        return raw
    return None
