"""Local repository public-key trust store (.flair/keys/) reusing Ed25519 SSH Auth Keys.

Never stores private keys inside the repository. Reuses OpenSSH ``ssh-ed25519`` key
formatting and fingerprint computation from ``commit_signing.py``.
"""
from __future__ import annotations

import base64
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .commit_signing import (
    _clean_fingerprint,
    _compute_fingerprint_from_blob,
    _key_blob_from_ssh_message,
    _normalize_public_key_blob,
)

TRUST_STORE_VERSION = 1


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_iso_utc(value: str | None) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def get_keys_dir(flair_dir: Path) -> Path:
    return flair_dir / "keys"


def get_trust_store_path(flair_dir: Path) -> Path:
    return get_keys_dir(flair_dir) / "trust.json"


def load_trust_store(flair_dir: Path) -> dict[str, Any]:
    path = get_trust_store_path(flair_dir)
    if not path.exists():
        return {"version": TRUST_STORE_VERSION, "keys": {}}
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"Malformed trust store at {path}: expected JSON object.")
    keys = data.get("keys")
    if not isinstance(keys, dict):
        data["keys"] = {}
    data.setdefault("version", TRUST_STORE_VERSION)
    return data


def save_trust_store(flair_dir: Path, data: dict[str, Any]) -> Path:
    keys_dir = get_keys_dir(flair_dir)
    keys_dir.mkdir(parents=True, exist_ok=True)
    path = get_trust_store_path(flair_dir)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=True)
    return path


def parse_openssh_ed25519_public_key(public_key_text: str) -> tuple[str, str, Ed25519PublicKey]:
    """Parse an OpenSSH Ed25519 public key string.

    Returns ``(normalized_openssh, fingerprint, Ed25519PublicKey)``.
    Raises ``ValueError`` for malformed or non-Ed25519 keys.
    """
    stripped = (public_key_text or "").strip()
    if not stripped:
        raise ValueError("Empty SSH public key.")

    # Allow multi-line files by taking the first non-empty, non-comment line.
    line = ""
    for raw_line in stripped.splitlines():
        candidate = raw_line.strip()
        if candidate and not candidate.startswith("#"):
            line = candidate
            break
    if not line:
        raise ValueError("No SSH public key entry found.")

    parts = line.split()
    if len(parts) < 2 or parts[0] != "ssh-ed25519":
        raise ValueError("Only OpenSSH 'ssh-ed25519' public keys are supported.")

    try:
        key_blob = base64.b64decode(parts[1].encode("ascii"), validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid base64 encoding in SSH public key: {exc}") from exc

    openssh_str = _normalize_public_key_blob(key_blob)
    try:
        loaded = serialization.load_ssh_public_key(openssh_str.encode("ascii"))
    except Exception as exc:
        raise ValueError(f"Invalid OpenSSH public key blob: {exc}") from exc

    if not isinstance(loaded, Ed25519PublicKey):
        raise ValueError("Only Ed25519 SSH public keys are supported.")

    fingerprint = _compute_fingerprint_from_blob(key_blob)
    return openssh_str, fingerprint, loaded


def trust_public_key(
    flair_dir: Path,
    public_key_text: str,
    *,
    label: str | None = None,
) -> dict[str, Any]:
    """Add or update a trusted Ed25519 public key in ``.flair/keys/trust.json``."""
    openssh_str, fingerprint, _ = parse_openssh_ed25519_public_key(public_key_text)
    store = load_trust_store(flair_dir)
    keys = store["keys"]

    existing = keys.get(fingerprint)
    if existing and existing.get("revokedAt"):
        raise ValueError(
            f"Key {fingerprint} was already revoked at {existing['revokedAt']}. "
            "Add a new key instead of re-trusting a revoked key."
        )

    entry = {
        "fingerprint": fingerprint,
        "publicKey": openssh_str,
        "label": label or (existing.get("label") if existing else None),
        "trustedAt": (existing.get("trustedAt") if existing else None) or utc_now_iso(),
        "revokedAt": None,
        "revocationReason": None,
        "compromised": False,
    }
    keys[fingerprint] = entry
    save_trust_store(flair_dir, store)
    return entry


def resolve_key_entry(store: dict[str, Any], key_id: str) -> tuple[str, dict[str, Any]]:
    """Resolve a key ID by exact fingerprint, digest, or unique prefix."""
    keys: dict[str, dict[str, Any]] = store.get("keys") or {}
    target = key_id.strip()
    if not target:
        raise ValueError("Key ID cannot be empty.")

    if target in keys:
        return target, keys[target]

    clean_target = _clean_fingerprint(target)
    matches = []
    for fp, entry in keys.items():
        clean_fp = _clean_fingerprint(fp)
        raw_digest = clean_fp.split("SHA256:", 1)[-1]
        if (
            clean_fp == clean_target
            or clean_fp.startswith(clean_target)
            or raw_digest.startswith(clean_target)
        ):
            matches.append((fp, entry))

    if not matches:
        raise ValueError(f"Key '{key_id}' not found in trust store.")
    if len(matches) > 1:
        names = ", ".join(fp for fp, _ in matches)
        raise ValueError(f"Key ID '{key_id}' is ambiguous. Matches: {names}")
    return matches[0]


def revoke_key(
    flair_dir: Path,
    key_id: str,
    *,
    reason: str | None = None,
    compromised: bool = False,
    revoked_at: str | None = None,
) -> dict[str, Any]:
    """Revoke a trusted key in ``.flair/keys/trust.json``."""
    store = load_trust_store(flair_dir)
    fp, entry = resolve_key_entry(store, key_id)

    entry["revokedAt"] = entry.get("revokedAt") or revoked_at or utc_now_iso()
    if reason is not None:
        entry["revocationReason"] = reason
    if compromised:
        entry["compromised"] = True

    store["keys"][fp] = entry
    save_trust_store(flair_dir, store)
    return entry


def find_trusted_key(flair_dir: Path, fingerprint: str) -> dict[str, Any] | None:
    """Look up a key entry by fingerprint in the local trust store."""
    if not fingerprint:
        return None
    store = load_trust_store(flair_dir)
    keys = store.get("keys") or {}
    if fingerprint in keys:
        return keys[fingerprint]
    clean_target = _clean_fingerprint(fingerprint)
    for fp, entry in keys.items():
        if _clean_fingerprint(fp) == clean_target:
            return entry
    return None


def evaluate_key_status_at(entry: dict[str, Any] | None, signed_at: str | None) -> tuple[bool, str]:
    """Evaluate whether a key was trusted and unrevoked when ``signed_at`` occurred."""
    if entry is None:
        return False, "untrusted key (not in .flair/keys/trust.json)"

    if entry.get("compromised"):
        reason = entry.get("revocationReason")
        suffix = f": {reason}" if reason else ""
        return False, f"key revoked as compromised{suffix}"

    revoked_at = entry.get("revokedAt")
    if revoked_at:
        signed_dt = parse_iso_utc(signed_at)
        revoked_dt = parse_iso_utc(revoked_at)
        if signed_dt is None or revoked_dt is None or signed_dt >= revoked_dt:
            reason = entry.get("revocationReason")
            suffix = f" ({reason})" if reason else ""
            return False, f"key revoked at {revoked_at}{suffix}"

    return True, "trusted"


def sign_domain_bytes(data: bytes, identity: Any) -> str:
    """Sign arbitrary canonical bytes with an ``SSHAgentIdentity`` and return raw Ed25519 hex signature."""
    signature_message = identity.agent_key.sign_ssh_data(data)
    signature_blob = _key_blob_from_ssh_message(signature_message)
    return signature_blob.hex()


def verify_ed25519_ssh_signature(public_key_openssh: str, data: bytes, signature_hex: str) -> bool:
    """Verify an Ed25519 hex signature created via OpenSSH agent/local key."""
    try:
        _, _, pubkey = parse_openssh_ed25519_public_key(public_key_openssh)
        sig_bytes = bytes.fromhex(signature_hex)
        pubkey.verify(sig_bytes, data)
        return True
    except (ValueError, InvalidSignature):
        return False
