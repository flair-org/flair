"""
Session management: stores session token and principal metadata in ~/.flair/session.json.
NOTE: We never store private keys.

Embedded token expiration (JWT `exp` claim or `universal` wallet `Expiration Time`) is
the single source of truth for Auth Session validity. Local `expires_at` is derived from
the token and only falls back to configured timeout for opaque tokens without embedded expiry.

Debashish Buragohain
"""
from __future__ import annotations

import base64
import json
import math
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from pydantic import BaseModel

from .config import DEFAULT_SESSION_TIMEOUT_MINUTES

# Match flair_frontend's 10-second clock-skew buffer so near-expired tokens
# fail fast locally instead of producing mid-flight 401 errors.
CLOCK_SKEW_BUFFER_SECONDS = 10

_B58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
_B58_MAP = {ch: idx for idx, ch in enumerate(_B58_ALPHABET)}
_MAX_EPOCH_SECONDS = 32503680000  # 3000-01-01T00:00:00Z sanity ceiling
_MAX_DECODE_TOKEN_LEN = 16384


def get_session_path() -> Path:
    """Resolve session path from FLAIR_CONFIG_DIR / FLAIR_HOME or default ~/.flair/session.json."""
    env_dir = os.environ.get("FLAIR_CONFIG_DIR") or os.environ.get("FLAIR_HOME")
    if env_dir:
        return Path(env_dir) / "session.json"
    return Path.home() / ".flair" / "session.json"


SESSION_PATH = get_session_path()


class Session(BaseModel):
    token: str
    principal: Optional[str]
    # SSH-MIGRATION: wallet_address currently holds the authenticated Solana pubkey from
    # browser login. May be renamed (e.g. signing_identity / ssh_fingerprint) when auth
    # and commit signing move to SSH; push.py reads this as the commit principal.
    wallet_address: Optional[str]
    expires_at: Optional[str]  # ISO 8601 UTC datetime string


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
    fallback_minutes: int = DEFAULT_SESSION_TIMEOUT_MINUTES,
) -> tuple[datetime, bool]:
    """Return (expires_at_utc, is_embedded) preferring the token's embedded expiry."""
    embedded = extract_token_expiry(token)
    if embedded is not None:
        return embedded, True
    safe_minutes = fallback_minutes if (fallback_minutes and fallback_minutes > 0) else DEFAULT_SESSION_TIMEOUT_MINUTES
    return datetime.now(timezone.utc) + timedelta(minutes=safe_minutes), False


def has_stored_session_file() -> bool:
    """Return True if a session.json file currently exists on disk."""
    return get_session_path().exists()


def load_session() -> Optional[Session]:
    """Load session from disk. Returns None if session doesn't exist or is expired."""
    session_path = get_session_path()
    if not session_path.exists():
        return None

    try:
        data = json.loads(session_path.read_text(encoding="utf-8"))
        session = Session(**data)

        # Authoritative check: embedded token expiry always supersedes local expires_at
        embedded_exp = extract_token_expiry(session.token)
        if embedded_exp is not None:
            if is_expiry_passed(embedded_exp):
                clear_session()
                return None
            session.expires_at = format_utc_iso(embedded_exp)
            return session

        # Fallback for opaque/non-JWT tokens without embedded expiry
        if session.expires_at:
            expires_dt = _parse_iso_utc(session.expires_at)
            if expires_dt is None or is_expiry_passed(expires_dt):
                clear_session()
                return None

        return session
    except Exception:
        return None


def save_session(session: Session):
    """Save session to disk with restrictive permissions where supported."""
    session_path = get_session_path()
    session_path.parent.mkdir(parents=True, exist_ok=True)
    session_path.write_text(session.model_dump_json(), encoding="utf-8")
    try:
        os.chmod(session_path, 0o600)
    except OSError:
        pass


def is_session_valid() -> bool:
    """Check if a valid, non-expired session exists."""
    session = load_session()
    return session is not None


def get_valid_token() -> Optional[str]:
    """Get valid token if session exists and hasn't expired. Returns None otherwise."""
    session = load_session()
    return session.token if session else None


def clear_session():
    """Delete session file."""
    session_path = get_session_path()
    if session_path.exists():
        session_path.unlink()
