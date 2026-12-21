"""
Commit signing utilities for canonical payload construction and SSH signing.

The payload canonicalization logic is shared by all signing methods.
"""
from __future__ import annotations
import base64
import hashlib
import json
from dataclasses import dataclass
from typing import Any, Dict, Optional, Sequence, TYPE_CHECKING

if TYPE_CHECKING:
    from paramiko.agent import Agent
    from paramiko.message import Message


@dataclass(frozen=True)
class SSHAgentIdentity:
    agent_key: Any
    public_key_openssh: str
    fingerprint: str


def normalize_json_value(value: Any) -> Any:
    """Recursively normalize JSON value with sorted keys for canonicalization."""
    if isinstance(value, dict):
        return {k: normalize_json_value(value[k]) for k in sorted(value.keys())}
    elif isinstance(value, list):
        return [normalize_json_value(item) for item in value]
    elif isinstance(value, float) and value.is_integer():
        return int(value)
    else:
        return value


def build_canonical_payload(
    session_jti: str,
    signed_at: str,
    params_ipfs_id: str,
    param_hash: str,
    previous_commit_hash: str,
    architecture: str,
    commit_type: str,
    message: str,
    metrics: Optional[Dict[str, Any]] = None,
    merged_parent_hashes: Optional[Sequence[str]] = None,
    *,
    reconstructed_param_hash: Optional[str] = None,
    codec: Optional[str] = None,
    compression_mode: Optional[str] = None,
    delta_encoding: Optional[str] = None,
    artifact_encoding: Optional[str] = None,
    artifact_format_version: Optional[int] = None,
    parameter_dtype: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Build canonical commit payload with deterministic field order (ADR 0011).
    Must match server-side CanonicalCommitPayload exactly.
    """
    sorted_merged = sorted(list(merged_parent_hashes)) if merged_parent_hashes else None
    return {
        "sessionJti": session_jti,
        "signedAt": signed_at,
        "paramsIpfsId": params_ipfs_id,
        "paramHash": param_hash,
        "reconstructedParamHash": reconstructed_param_hash,
        "codec": codec,
        "compressionMode": compression_mode,
        "deltaEncoding": delta_encoding,
        "artifactEncoding": artifact_encoding,
        "artifactFormatVersion": artifact_format_version,
        "parameterDtype": parameter_dtype,
        "previousCommitHash": previous_commit_hash,
        "architecture": architecture,
        "architectureHash": None,
        "commitType": commit_type,
        "mergedParentHashes": sorted_merged,
        "message": message,
        "metrics": normalize_json_value(metrics or {}),
    }


def canonicalize_payload(payload: Dict[str, Any]) -> str:
    """
    Convert canonical payload to deterministic JSON string.
    Uses the payload's explicit field order and no whitespace for exact server-side matching.

    SSH-MIGRATION: keep this byte order aligned with server canonicalization
    so SSH and Solana signers hash/sign identical bytes.
    """
    payload_to_serialize = dict(payload)
    if "metrics" in payload_to_serialize:
        payload_to_serialize["metrics"] = normalize_json_value(payload_to_serialize["metrics"])
    return json.dumps(payload_to_serialize, separators=(",", ":"), sort_keys=False)


def compute_payload_hash(payload: Dict[str, Any]) -> str:
    """Compute SHA256 hash of canonical payload."""
    canonical_json = canonicalize_payload(payload)
    hash_obj = hashlib.sha256(canonical_json.encode("utf-8"))
    return hash_obj.hexdigest()


def extract_jti_from_jwt(token: str) -> Optional[str]:
    """Extract the session jti from a JWT without verifying its signature."""
    try:
        parts = token.split('.')
        if len(parts) != 3:
            return None

        payload_segment = parts[1]
        padding = '=' * (-len(payload_segment) % 4)
        payload_bytes = base64.urlsafe_b64decode(payload_segment + padding)
        payload = json.loads(payload_bytes.decode('utf-8'))
        jti = payload.get('jti')
        return jti if isinstance(jti, str) and jti else None
    except Exception:
        return None


def _normalize_public_key_blob(public_key_blob: bytes) -> str:
    return f"ssh-ed25519 {base64.b64encode(public_key_blob).decode('ascii')}"


def _compute_fingerprint_from_blob(public_key_blob: bytes) -> str:
    fingerprint = base64.b64encode(hashlib.sha256(public_key_blob).digest()).decode("ascii").rstrip("=")
    return f"ssh:SHA256:{fingerprint}"


def _clean_fingerprint(fp: str) -> str:
    """Normalize fingerprint string by stripping 'ssh:' prefix and extra whitespace."""
    clean = fp.strip()
    if clean.startswith("ssh:"):
        clean = clean[4:]
    return clean


class LocalDiskSSHKey:
    """Wrapper for a local Ed25519 SSH private key file to act like an ssh-agent key."""
    def __init__(self, key_path: Path):
        self.key_path = key_path
        from cryptography.hazmat.primitives import serialization
        key_bytes = key_path.read_bytes()
        self._private_key = serialization.load_ssh_private_key(key_bytes, password=None)

    def asbytes(self) -> bytes:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        pub_key: Ed25519PublicKey = self._private_key.public_key()
        # OpenSSH wire format for ed25519 public key
        # string "ssh-ed25519" + string <32-byte raw pubkey>
        raw_pub = pub_key.public_bytes(
            encoding=serialization.Encoding.Raw,
            format=serialization.PublicFormat.Raw,
        )
        from paramiko.message import Message
        msg = Message()
        msg.add_string("ssh-ed25519")
        msg.add_string(raw_pub)
        return msg.asbytes()

    def sign_ssh_data(self, data: bytes) -> "Message":
        raw_sig = self._private_key.sign(data)
        from paramiko.message import Message
        msg = Message()
        msg.add_string("ssh-ed25519")
        msg.add_string(raw_sig)
        return msg


def _key_blob_from_ssh_message(message: "Message") -> bytes:
    from paramiko.message import Message
    parsed = Message(message.asbytes())
    _ = parsed.get_text()
    return parsed.get_string()


def load_ssh_agent_identities() -> list[SSHAgentIdentity]:
    """Load all keys currently available through ssh-agent or local default key."""
    identities: list[SSHAgentIdentity] = []
    try:
        from paramiko.agent import Agent
        agent = Agent()
        for agent_key in agent.get_keys():
            public_blob = agent_key.asbytes()
            public_key_openssh = _normalize_public_key_blob(public_blob)
            fingerprint = _compute_fingerprint_from_blob(public_blob)
            identities.append(
                SSHAgentIdentity(
                    agent_key=agent_key,
                    public_key_openssh=public_key_openssh,
                    fingerprint=fingerprint,
                )
            )
    except Exception:
        pass

    # Fallback to local default SSH key if agent has no keys or is unavailable
    from pathlib import Path
    default_key = Path.home() / ".ssh" / "id_ed25519_flair"
    if default_key.exists():
        try:
            local_key = LocalDiskSSHKey(default_key)
            public_blob = local_key.asbytes()
            public_key_openssh = _normalize_public_key_blob(public_blob)
            fingerprint = _compute_fingerprint_from_blob(public_blob)
            # Avoid duplicate if already loaded from agent
            if not any(_clean_fingerprint(i.fingerprint) == _clean_fingerprint(fingerprint) for i in identities):
                identities.append(
                    SSHAgentIdentity(
                        agent_key=local_key,
                        public_key_openssh=public_key_openssh,
                        fingerprint=fingerprint,
                    )
                )
        except Exception:
            pass

    return identities


def sign_canonical_payload(payload: Dict[str, Any], identity: SSHAgentIdentity) -> Optional[str]:
    """Sign canonical payload using ssh-agent and return a hex signature."""
    try:
        canonical_json = canonicalize_payload(payload)
        signature_message = identity.agent_key.sign_ssh_data(canonical_json.encode("utf-8"))
        signature_blob = _key_blob_from_ssh_message(signature_message)
        return signature_blob.hex()
    except Exception:
        return None


def find_agent_identity_by_fingerprint(fingerprint: str, identities: Optional[Sequence[SSHAgentIdentity]] = None) -> Optional[SSHAgentIdentity]:
    candidate_identities = list(identities) if identities is not None else load_ssh_agent_identities()
    clean_target = _clean_fingerprint(fingerprint)
    for identity in candidate_identities:
        if _clean_fingerprint(identity.fingerprint) == clean_target:
            return identity
    return None


def verify_ssh_identity_matches_fingerprint(identity: SSHAgentIdentity, fingerprint: str) -> bool:
    """Verify the loaded ssh-agent identity matches a registered SSH fingerprint."""
    return _clean_fingerprint(identity.fingerprint) == _clean_fingerprint(fingerprint)

