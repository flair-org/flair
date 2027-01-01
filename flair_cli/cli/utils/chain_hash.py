"""Immutable ``chainHash`` and offline ``localSignature`` utilities (ADR 0014).

Separate from push-time ``CanonicalCommitPayload`` (ADR 0009 / ADR 0011) so offline
local commits remain verifiable across UUID-to-SHA-256 Commit Hash Reconciliation.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import yaml

from .commit_signing import (
    SSHAgentIdentity,
    load_ssh_agent_identities,
    normalize_json_value,
)
from .key_store import (
    evaluate_key_status_at,
    find_trusted_key,
    sign_domain_bytes,
    utc_now_iso,
    verify_ed25519_ssh_signature,
)
from .local_commits import _get_commit_by_hash

GENESIS_COMMIT_HASH = "_GENESIS_COMMIT_"
LOCAL_COMMIT_SIGNATURE_DOMAIN = "flair-local-commit-v1"


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """Serialize payload deterministically to UTF-8 JSON bytes."""
    normalized = normalize_json_value(payload)
    return json.dumps(normalized, separators=(",", ":"), sort_keys=True).encode("utf-8")


def load_policy(flair_dir: Path) -> dict[str, Any]:
    """Load optional ``.flair/policy.yaml`` with safe defaults."""
    defaults: dict[str, Any] = {
        "require_signature": False,
        "require_eval": False,
        "require_independent_eval": False,
        "require_sandbox": False,
        "allow_self_approval": False,
        "protected_branches": [],
        "protected_tags": [],
    }
    policy_path = flair_dir / "policy.yaml"
    if not policy_path.exists():
        return defaults
    try:
        loaded = yaml.safe_load(policy_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            defaults.update(loaded)
    except Exception as exc:
        raise ValueError(f"Failed to parse {policy_path}: {exc}") from exc
    return defaults


def resolve_commit_artifact_hash(commit_data: dict[str, Any]) -> str | None:
    """Return the immutable wire artifact hash recorded on a commit."""
    commit_type = commit_data.get("commitType")
    if commit_type == "DELTA" and isinstance(commit_data.get("deltaParams"), dict):
        delta_hash = commit_data["deltaParams"].get("hash")
        if delta_hash:
            return str(delta_hash)

    params_info = commit_data.get("params")
    if isinstance(params_info, dict):
        compressed = params_info.get("compressed")
        if isinstance(compressed, dict) and compressed.get("hash"):
            return str(compressed["hash"])
        if params_info.get("hash"):
            return str(params_info["hash"])

    return commit_data.get("paramHash")


def build_chain_hash_payload(
    commit_data: dict[str, Any],
    *,
    previous_commit_chain_hash: str,
    merged_parent_chain_hashes: list[str] | None = None,
) -> dict[str, Any]:
    """Build deterministic immutable birth-time payload hashed into ``chainHash``."""
    sorted_merged = sorted(merged_parent_chain_hashes) if merged_parent_chain_hashes else None
    metrics = commit_data.get("metrics")
    provenance = commit_data.get("provenance")
    return {
        "previousCommitChainHash": previous_commit_chain_hash,
        "mergedParentChainHashes": sorted_merged,
        "paramHash": resolve_commit_artifact_hash(commit_data),
        "reconstructedParamHash": commit_data.get("reconstructedParamHash"),
        "architectureHash": commit_data.get("architectureHash"),
        "classSpaceHash": commit_data.get("classSpaceHash"),
        "commitType": commit_data.get("commitType"),
        "artifactEncoding": commit_data.get("artifactEncoding"),
        "codec": commit_data.get("codec"),
        "compressionMode": commit_data.get("compressionMode"),
        "deltaEncoding": commit_data.get("deltaEncoding"),
        "artifactFormatVersion": commit_data.get("artifactFormatVersion"),
        "parameterDtype": commit_data.get("parameterDtype"),
        "message": commit_data.get("message"),
        "timestamp": commit_data.get("createdAt"),
        "metrics": normalize_json_value(metrics) if metrics is not None else {},
        "provenance": normalize_json_value(provenance) if provenance is not None else None,
    }


def compute_chain_hash(
    commit_data: dict[str, Any],
    *,
    previous_commit_chain_hash: str,
    merged_parent_chain_hashes: list[str] | None = None,
) -> str:
    """Compute SHA-256 hex digest over canonical birth-time commit fields."""
    payload = build_chain_hash_payload(
        commit_data,
        previous_commit_chain_hash=previous_commit_chain_hash,
        merged_parent_chain_hashes=merged_parent_chain_hashes,
    )
    return hashlib.sha256(canonical_json_bytes(payload)).hexdigest()


def build_local_signature_payload(chain_hash: str, signed_at: str) -> dict[str, Any]:
    return {
        "domain": LOCAL_COMMIT_SIGNATURE_DOMAIN,
        "chainHash": chain_hash,
        "signedAt": signed_at,
    }


def sign_chain_hash(
    chain_hash: str,
    identity: SSHAgentIdentity,
    *,
    signed_at: str | None = None,
) -> dict[str, Any]:
    """Create a domain-separated Ed25519 ``localSignature`` envelope over ``chainHash``."""
    ts = signed_at or utc_now_iso()
    payload = build_local_signature_payload(chain_hash, ts)
    sig_hex = sign_domain_bytes(canonical_json_bytes(payload), identity)
    return {
        "algorithm": "ssh-ed25519",
        "keyFingerprint": identity.fingerprint,
        "signature": sig_hex,
        "signedAt": ts,
        "domain": LOCAL_COMMIT_SIGNATURE_DOMAIN,
    }


def resolve_parent_chain_hash(previous_commit_hash: str | None) -> str:
    """Resolve ``previousCommitChainHash`` for a commit given its parent ``commitHash``."""
    if not previous_commit_hash or previous_commit_hash == GENESIS_COMMIT_HASH:
        return GENESIS_COMMIT_HASH
    parent_result = _get_commit_by_hash(previous_commit_hash)
    if not parent_result:
        raise ValueError(f"Parent commit '{previous_commit_hash[:16]}...' not found locally.")
    parent_data, _ = parent_result
    parent_chain_hash = parent_data.get("chainHash")
    if not parent_chain_hash:
        raise ValueError(
            f"Parent commit '{previous_commit_hash[:16]}...' is missing required 'chainHash'."
        )
    return str(parent_chain_hash)


def resolve_merged_parent_chain_hashes(merged_parent_hashes: list[str] | None) -> list[str] | None:
    if not merged_parent_hashes:
        return None
    resolved: list[str] = []
    for parent_hash in merged_parent_hashes:
        parent_result = _get_commit_by_hash(parent_hash)
        if not parent_result:
            raise ValueError(f"Merged parent commit '{parent_hash[:16]}...' not found locally.")
        parent_data, _ = parent_result
        parent_chain_hash = parent_data.get("chainHash")
        if not parent_chain_hash:
            raise ValueError(
                f"Merged parent commit '{parent_hash[:16]}...' is missing required 'chainHash'."
            )
        resolved.append(str(parent_chain_hash))
    return sorted(resolved)


def stamp_commit_integrity(
    commit_data: dict[str, Any],
    flair_dir: Path,
    *,
    previous_commit_hash: str | None,
    merged_parent_hashes: list[str] | None = None,
) -> tuple[dict[str, Any], str | None]:
    """Attach ``createdAt``, ``previousCommitChainHash``, ``mergedParentChainHashes``,
    ``chainHash``, and optional ``localSignature`` to a finalizing commit.

    Returns ``(updated_commit_data, warning_message_or_none)``.
    Raises ``RuntimeError`` when ``policy.yaml`` requires signatures and no SSH key is available.
    """
    policy = load_policy(flair_dir)
    require_sig = bool(policy.get("require_signature"))

    if not commit_data.get("createdAt"):
        commit_data["createdAt"] = utc_now_iso()

    prev_chain_hash = resolve_parent_chain_hash(previous_commit_hash)
    merged_chain_hashes = resolve_merged_parent_chain_hashes(merged_parent_hashes)

    commit_data["previousCommitChainHash"] = prev_chain_hash
    commit_data["mergedParentChainHashes"] = merged_chain_hashes

    chain_hash = compute_chain_hash(
        commit_data,
        previous_commit_chain_hash=prev_chain_hash,
        merged_parent_chain_hashes=merged_chain_hashes,
    )
    commit_data["chainHash"] = chain_hash

    identities = load_ssh_agent_identities()
    if identities:
        identity = identities[0]
        commit_data["localSignature"] = sign_chain_hash(chain_hash, identity)
        return commit_data, None

    if require_sig:
        raise RuntimeError(
            "Repository policy requires signed commits (require_signature: true), "
            "but no Ed25519 SSH Auth Key is available in ssh-agent or ~/.ssh/id_ed25519_flair."
        )

    commit_data["localSignature"] = None
    return (
        commit_data,
        "No SSH Auth Key found; commit created unsigned. Set up a key with 'flair auth ssh setup' to sign commits.",
    )


def verify_commit_chain_hash(commit_data: dict[str, Any]) -> tuple[bool, str]:
    """Recompute and verify ``chainHash`` on a single commit (no legacy fallback)."""
    recorded = commit_data.get("chainHash")
    if not recorded or not isinstance(recorded, str):
        return False, "missing required field 'chainHash'"

    prev_chain = commit_data.get("previousCommitChainHash")
    if not prev_chain or not isinstance(prev_chain, str):
        return False, "missing required field 'previousCommitChainHash'"

    merged_chain = commit_data.get("mergedParentChainHashes")
    if merged_chain is not None and not isinstance(merged_chain, list):
        return False, "invalid 'mergedParentChainHashes' (expected list or null)"

    expected = compute_chain_hash(
        commit_data,
        previous_commit_chain_hash=prev_chain,
        merged_parent_chain_hashes=merged_chain,
    )
    if recorded != expected:
        return False, f"chainHash mismatch (recorded {recorded[:16]}..., expected {expected[:16]}...)"

    return True, "ok"


def verify_commit_local_signature(
    commit_data: dict[str, Any],
    flair_dir: Path,
) -> tuple[str, str]:
    """Verify ``localSignature`` against ``.flair/keys/trust.json``.

    Returns ``(status, detail)`` where ``status`` is one of:
    ``"valid"`` | ``"unsigned"`` | ``"invalid"``.
    """
    sig = commit_data.get("localSignature")
    if not sig:
        return "unsigned", "commit is unsigned"

    if not isinstance(sig, dict):
        return "invalid", "malformed localSignature object"

    algo = sig.get("algorithm")
    fp = sig.get("keyFingerprint")
    sig_hex = sig.get("signature")
    signed_at = sig.get("signedAt")
    domain = sig.get("domain") or LOCAL_COMMIT_SIGNATURE_DOMAIN

    if algo != "ssh-ed25519":
        return "invalid", f"unsupported signature algorithm: {algo!r}"
    if domain != LOCAL_COMMIT_SIGNATURE_DOMAIN:
        return "invalid", f"unexpected signature domain: {domain!r}"
    if not fp or not sig_hex or not signed_at:
        return "invalid", "localSignature is missing required fields (keyFingerprint, signature, signedAt)"

    chain_hash = commit_data.get("chainHash")
    if not chain_hash:
        return "invalid", "cannot verify signature without chainHash"

    entry = find_trusted_key(flair_dir, fp)
    trusted_ok, trust_reason = evaluate_key_status_at(entry, signed_at)
    if not trusted_ok:
        return "invalid", f"key {fp}: {trust_reason}"

    assert entry is not None
    payload = build_local_signature_payload(chain_hash, signed_at)
    if not verify_ed25519_ssh_signature(entry["publicKey"], canonical_json_bytes(payload), sig_hex):
        return "invalid", f"Ed25519 signature verification failed for key {fp}"

    return "valid", f"signed by {fp} at {signed_at}"
