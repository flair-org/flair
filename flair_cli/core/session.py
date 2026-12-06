"""
Session management: stores session tokens and principal metadata via a pluggable
SessionStore seam (defaulting to ~/.flair/session.json with 0o600 permissions and
atomic replacement).
NOTE: We never store private keys or raw user passwords.

Embedded token expiration (JWT `exp` claim or `universal` wallet `Expiration Time`) is
the single source of truth for Auth Session validity. Local `expires_at` is derived from
the token and only falls back to configured timeout for opaque tokens without embedded expiry.

Debashish Buragohain
"""
from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import math
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator, Optional, Protocol

from pydantic import BaseModel

from .config import (
    DEFAULT_CLI_PASSWORD_SESSION_TIMEOUT_MINUTES,
    DEFAULT_CLI_SSH_SESSION_TIMEOUT_MINUTES,
    DEFAULT_SESSION_TIMEOUT_MINUTES,
)

# Match flair_frontend's 10-second clock-skew buffer so near-expired tokens
# fail fast locally instead of producing mid-flight 401 errors.
CLOCK_SKEW_BUFFER_SECONDS = 10

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_MAP = {ch: idx for idx, ch in enumerate(_B58_ALPHABET)}
_MAX_EPOCH_SECONDS = 32503680000  # 3000-01-01T00:00:00Z sanity ceiling
_MAX_DECODE_TOKEN_LEN = 16384
_STALE_REFRESH_LOCK_SECONDS = 30.0


def get_session_path() -> Path:
    """Resolve session path from FLAIR_CONFIG_DIR / FLAIR_HOME or default ~/.flair/session.json."""
    env_dir = os.environ.get("FLAIR_CONFIG_DIR") or os.environ.get("FLAIR_HOME")
    if env_dir:
        return Path(env_dir) / "session.json"
    return Path.home() / ".flair" / "session.json"


SESSION_PATH = get_session_path()


class Session(BaseModel):
    token: str
    principal: Optional[str] = None
    # Linked Solana wallet address (when the User has a WALLET AuthIdentity).
    # Canonical identity is always `principal`; both are checked uniformly.
    wallet_address: Optional[str] = None
    expires_at: Optional[str] = None  # ISO 8601 UTC datetime string
    # Pluggable auth method seam: "browser" | "ssh" | "password" | "pat"
    auth_method: str = "browser"
    ssh_fingerprint: Optional[str] = None
    key_path: Optional[str] = None
    # Local Credential (auth_method == "password") rotating Refresh Token metadata
    refresh_token: Optional[str] = None
    refresh_expires_at: Optional[str] = None  # ISO 8601 UTC datetime string
    username: Optional[str] = None
    email: Optional[str] = None


class SessionStore(Protocol):
    """Pluggable credential storage seam (FileSessionStore default; future OS keyring)."""

    def exists(self) -> bool: ...

    def load_raw(self) -> Optional[Session]: ...

    def save(self, session: Session) -> None: ...

    def clear(self) -> None: ...


class FileSessionStore:
    """Default file-backed SessionStore writing atomically with 0o600 permissions."""

    def exists(self) -> bool:
        return get_session_path().exists()

    def load_raw(self) -> Optional[Session]:
        session_path = get_session_path()
        if not session_path.exists():
            return None
        try:
            data = json.loads(session_path.read_text(encoding="utf-8"))
            return Session(**data)
        except Exception:
            return None

    def save(self, session: Session) -> None:
        session_path = get_session_path()
        session_path.parent.mkdir(parents=True, exist_ok=True)
        payload = session.model_dump_json()
        tmp_path = session_path.parent / f".{session_path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        try:
            tmp_path.write_text(payload, encoding="utf-8")
            try:
                os.chmod(tmp_path, 0o600)
            except OSError:
                pass
            os.replace(tmp_path, session_path)
            try:
                os.chmod(session_path, 0o600)
            except OSError:
                pass
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass

    def clear(self) -> None:
        session_path = get_session_path()
        if session_path.exists():
            session_path.unlink()


_ACTIVE_SESSION_STORE: SessionStore = FileSessionStore()


def get_session_store() -> SessionStore:
    """Return the active SessionStore implementation."""
    return _ACTIVE_SESSION_STORE


def set_session_store(store: SessionStore) -> None:
    """Replace the active SessionStore implementation (e.g. OS keyring or test double)."""
    global _ACTIVE_SESSION_STORE
    _ACTIVE_SESSION_STORE = store


@contextmanager
def session_refresh_lock(timeout_seconds: float = 10.0) -> Iterator[None]:
    """Cross-platform inter-process lock around single-use Refresh Token rotation.

    Prevents concurrent CLI invocations from submitting the same single-use Refresh Token
    simultaneously and triggering backend REFRESH_TOKEN_REUSED family revocation.
    """
    session_path = get_session_path()
    session_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = session_path.parent / ".session.refresh.lock"

    deadline = time.monotonic() + max(0.1, timeout_seconds)
    lock_fd: Optional[int] = None

    while True:
        try:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(lock_fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(lock_fd)
            lock_fd = None
            break
        except FileExistsError:
            # Evict abandoned lockfiles left behind by hard-killed processes
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > _STALE_REFRESH_LOCK_SECONDS:
                    lock_path.unlink()
                    continue
            except OSError:
                pass

            if time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for Flair session refresh lock.")
            time.sleep(0.025)

    try:
        yield
    finally:
        try:
            if lock_path.exists():
                lock_path.unlink()
        except OSError:
            pass


def format_utc_iso(dt: datetime) -> str:
    """Format a datetime as an ISO 8601 UTC string with trailing 'Z'."""
    utc_dt = dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return utc_dt.isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str) -> Optional[datetime]:
    try:
        normalized = raw.strip().replace("Z", "+00:00")
        dt = datetime.fromisoformat(normalized)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def _decode_base64url_json(segment: str) -> Optional[dict]:
    if not segment or len(segment) > _MAX_DECODE_TOKEN_LEN:
        return None
    try:
        padded = segment + ("=" * ((4 - len(segment) % 4) % 4))
        raw_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
        parsed = json.loads(raw_bytes.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _b58decode(text: str) -> Optional[bytes]:
    if not text or len(text) > _MAX_DECODE_TOKEN_LEN:
        return None
    num = 0
    for ch in text:
        val = _B58_MAP.get(ch)
        if val is None:
            return None
        num = num * 58 + val
    leading_zeros = 0
    for ch in text:
        if ch == "1":
            leading_zeros += 1
        else:
            break
    byte_len = (num.bit_length() + 7) // 8
    decoded = num.to_bytes(byte_len, "big") if byte_len > 0 else b""
    return (b"\x00" * leading_zeros) + decoded


def extract_token_expiry(token: str) -> Optional[datetime]:
    """Extract authoritative UTC expiration from a JWT `exp` or `universal` wallet token.

    This is strictly a client-side expiry check; cryptographic signature verification is
    always performed by flairhub-backend.
    """
    if not token or not isinstance(token, str) or len(token) > _MAX_DECODE_TOKEN_LEN:
        return None

    clean = token.strip()
    if clean.lower().startswith("bearer "):
        clean = clean[7:].strip()

    # 1. Standard JWT (header.payload.signature)
    parts = clean.split(".")
    if len(parts) == 3 and not clean.lower().startswith("universal"):
        header = _decode_base64url_json(parts[0])
        payload = _decode_base64url_json(parts[1])
        if header is not None and payload is not None and "exp" in payload:
            exp = payload.get("exp")
            if (
                isinstance(exp, (int, float))
                and not isinstance(exp, bool)
                and math.isfinite(exp)
                and 0 < exp < _MAX_EPOCH_SECONDS
            ):
                return datetime.fromtimestamp(exp, tz=timezone.utc)
            return None

    # 2. Legacy `universal` Solana wallet token (`universal<pk>.<b58_msg>.<b58_sig>`)
    universal_candidate = clean
    if universal_candidate.lower().startswith("universal"):
        universal_candidate = universal_candidate[9:].strip()
    u_parts = universal_candidate.split(".")
    if len(u_parts) == 3:
        msg_bytes = _b58decode(u_parts[1])
        if msg_bytes:
            try:
                msg_text = msg_bytes.decode("utf-8")
                for line in msg_text.splitlines():
                    stripped = line.strip()
                    if stripped.lower().startswith("expiration time:"):
                        exp_str = stripped.split(":", 1)[1].strip()
                        parsed_dt = _parse_iso_utc(exp_str)
                        if parsed_dt is not None:
                            return parsed_dt
            except Exception:
                return None

    return None


def is_expiry_passed(
    expires_at: datetime,
    skew_seconds: int = CLOCK_SKEW_BUFFER_SECONDS,
) -> bool:
    """Return True if expires_at is in the past or within the clock-skew buffer."""
    expires_utc = (
        expires_at.astimezone(timezone.utc)
        if expires_at.tzinfo
        else expires_at.replace(tzinfo=timezone.utc)
    )
    now_utc = datetime.now(timezone.utc)
    return (now_utc + timedelta(seconds=skew_seconds)) >= expires_utc


def resolve_session_expiry(
    token: str,
    fallback_minutes: Optional[int] = None,
    auth_method: str = "browser",
) -> tuple[datetime, bool]:
    """Return (expires_at_utc, is_embedded) preferring the token's embedded expiry."""
    embedded = extract_token_expiry(token)
    if embedded is not None:
        return embedded, True
    if auth_method == "ssh":
        default_minutes = DEFAULT_CLI_SSH_SESSION_TIMEOUT_MINUTES
    elif auth_method == "password":
        default_minutes = DEFAULT_CLI_PASSWORD_SESSION_TIMEOUT_MINUTES
    else:
        default_minutes = DEFAULT_SESSION_TIMEOUT_MINUTES
    safe_minutes = fallback_minutes if (fallback_minutes and fallback_minutes > 0) else default_minutes
    return datetime.now(timezone.utc) + timedelta(minutes=safe_minutes), False


def is_refresh_token_valid(session: Optional[Session]) -> bool:
    """Return True if `session` holds a non-expired Refresh Token."""
    if not session or not session.refresh_token:
        return False
    if session.refresh_expires_at:
        expires_dt = _parse_iso_utc(session.refresh_expires_at)
        if expires_dt is None or is_expiry_passed(expires_dt):
            return False
    return True


def has_stored_session_file() -> bool:
    """Return True if a stored session currently exists in the active SessionStore."""
    return get_session_store().exists()


def load_session_raw() -> Optional[Session]:
    """Read session from store without validating expiry or mutating/clearing it."""
    return get_session_store().load_raw()


def _is_session_token_expired(session: Session) -> tuple[bool, Optional[str]]:
    """Check whether `session.token` is expired, returning (is_expired, canonical_expires_at)."""
    embedded_exp = extract_token_expiry(session.token)
    if embedded_exp is not None:
        return is_expiry_passed(embedded_exp), format_utc_iso(embedded_exp)

    if session.expires_at:
        expires_dt = _parse_iso_utc(session.expires_at)
        if expires_dt is None or is_expiry_passed(expires_dt):
            return True, session.expires_at
        return False, format_utc_iso(expires_dt)

    return False, session.expires_at


def load_session(auto_renew: bool = True) -> Optional[Session]:
    """Load active session from store.

    Strict invariants:
    - If no session exists (e.g., after `flair auth logout`), NEVER auto-authenticate.
    - If `auth_method == "browser"` (or legacy session without `auth_method`) and expired,
      auto-clear stored session and return `None` (NEVER fall back to SSH/password auto-auth).
    - If `auth_method == "ssh"` and expired:
      - When `auto_renew=True`, silently renew via SSH challenge-response and save the fresh JWT.
        If the key was revoked on the backend (`401`), clear stored session and return `None`.
        On offline/network or passphrase errors, preserve SSH binding and return `None`.
      - When `auto_renew=False`, return `None` without deleting the SSH binding.
    - If `auth_method == "password"` and expired:
      - If no valid Refresh Token remains, clear stored session and return `None`.
      - When `auto_renew=True`, silently rotate via `POST /auth/refresh` under the refresh lock.
        If rejected/reused (`401`), clear stored session and return `None`.
        On offline/network errors, preserve the Refresh Token binding and return `None`.
      - When `auto_renew=False`, return `None` without deleting the valid Refresh Token binding.
    - If `auth_method == "pat"` (future HTTPS PAT seam), return active token unless expired.
    """
    session = load_session_raw()
    if session is None:
        return None

    expired, canonical_exp = _is_session_token_expired(session)
    if not expired:
        if canonical_exp:
            session.expires_at = canonical_exp
        return session

    if session.auth_method == "ssh":
        if not auto_renew:
            return None
        from .auth_providers import SshKeyRevokedError, renew_ssh_session

        try:
            return renew_ssh_session(session)
        except SshKeyRevokedError:
            clear_session()
            return None
        except Exception:
            return None

    if session.auth_method == "password":
        if not is_refresh_token_valid(session):
            clear_session()
            return None
        if not auto_renew:
            return None
        from .auth_providers import RefreshTokenRevokedError, refresh_password_session

        try:
            return refresh_password_session(session)
        except RefreshTokenRevokedError:
            clear_session()
            return None
        except Exception:
            return None

    # Browser / non-renewable session: purge stale file and return None
    clear_session()
    return None


def save_session(session: Session):
    """Save session via the active SessionStore."""
    get_session_store().save(session)


def is_session_valid() -> bool:
    """Check if a valid, non-expired session exists."""
    session = load_session()
    return session is not None


def get_valid_token() -> Optional[str]:
    """Get valid token if session exists and hasn't expired. Returns None otherwise."""
    session = load_session()
    return session.token if session else None


def clear_session():
    """Clear active session via the active SessionStore."""
    get_session_store().clear()
