"""Governance store for Review Records, Tags, and policy.yaml checks (ADR 0014).

Strictly reuses existing Flair roles (``owner`` / ``Admin`` / ``Contributor``) with no
additional role taxonomy. All sidecars bind cryptographically to ``chainHash`` and keep
``commitHash`` solely as a non-signed lookup pointer updated during reconciliation.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from .audit_log import append_audit_event
from .chain_hash import (
    canonical_json_bytes,
    load_policy,
    verify_commit_chain_hash,
    verify_commit_local_signature,
)
from .commit_signing import SSHAgentIdentity, _clean_fingerprint, load_ssh_agent_identities
from .eval_store import find_eval_record, load_all_eval_records, verify_eval_record_static
from .key_store import sign_domain_bytes, utc_now_iso

REVIEW_SIGNATURE_DOMAIN = "flair-review-record-v1"
TAG_SIGNATURE_DOMAIN = "flair-tag-v1"
TAG_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")


def get_reviews_dir(flair_dir: Path) -> Path:
    return flair_dir / "reviews"


def get_tags_path(flair_dir: Path) -> Path:
    return flair_dir / "tags.json"


def resolve_local_role(flair_dir: Path, principal: str | None) -> str:
    """Resolve existing Flair role (``Admin`` or ``Contributor``) from cached repo.json."""
    if not principal:
        return "Contributor"
    repo_file = flair_dir / "repo.json"
    if not repo_file.exists():
        return "Contributor"
    try:
        repo_cfg = json.loads(repo_file.read_text(encoding="utf-8"))
    except Exception:
        return "Contributor"

    owner = repo_cfg.get("ownerAddress") or repo_cfg.get("owner")
    admin_ids = set(repo_cfg.get("adminIds") or [])
    if owner and principal == owner:
        return "Admin"
    if principal in admin_ids:
        return "Admin"
    # Local-only unlinked repo owned by "local" defaults to Admin only for the local owner.
    if owner == "local" and principal == "local":
        return "Admin"
    return "Contributor"


def _compute_review_hash(record: dict[str, Any]) -> str:
    excluded = {"commitHash", "signature", "reviewId", "recordHash"}
    body = {k: v for k, v in record.items() if k not in excluded}
    return hashlib.sha256(canonical_json_bytes(body)).hexdigest()


def load_all_review_records(flair_dir: Path) -> list[dict[str, Any]]:
    reviews_dir = get_reviews_dir(flair_dir)
    if not reviews_dir.exists():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(reviews_dir.glob("*.json")):
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    records.sort(key=lambda r: (r.get("createdAt") or "", r.get("reviewId") or ""))
    return records


def has_approved_review(flair_dir: Path, chain_hash: str) -> bool:
    return any(
        r.get("chainHash") == chain_hash and r.get("decision") == "APPROVED"
        for r in load_all_review_records(flair_dir)
    )


def create_review_request(
    flair_dir: Path,
    commit_data: dict[str, Any],
    *,
    requester: str,
    message: str | None = None,
) -> dict[str, Any]:
    chain_hash = commit_data.get("chainHash")
    if not chain_hash:
        raise ValueError("Target commit is missing required 'chainHash'.")
    record: dict[str, Any] = {
        "version": 1,
        "domain": REVIEW_SIGNATURE_DOMAIN,
        "decision": "REQUESTED",
        "chainHash": str(chain_hash),
        "commitHash": str(commit_data.get("commitHash")),
        "reviewer": requester,
        "role": resolve_local_role(flair_dir, requester),
        "message": message or "Review requested",
        "evalResultId": None,
        "createdAt": utc_now_iso(),
    }
    rec_hash = _compute_review_hash(record)
    record["recordHash"] = rec_hash
    record["reviewId"] = rec_hash[:16]
    record["signature"] = None

    reviews_dir = get_reviews_dir(flair_dir)
    reviews_dir.mkdir(parents=True, exist_ok=True)
    (reviews_dir / f"{record['reviewId']}.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")

    append_audit_event(
        flair_dir,
        "review.request",
        actor=requester,
        details={"reviewId": record["reviewId"], "chainHash": str(chain_hash)},
    )
    return record


def create_review_decision(
    flair_dir: Path,
    commit_data: dict[str, Any],
    *,
    decision: str,
    message: str,
    reviewer: str,
    role: str | None = None,
    eval_result_id: str | None = None,
    identity: SSHAgentIdentity | None = None,
) -> dict[str, Any]:
    """Create and persist a signed ``APPROVED`` or ``REJECTED`` Review Record sidecar."""
    normalized = decision.strip().upper()
    if normalized not in ("APPROVED", "REJECTED"):
        raise ValueError("Decision must be 'APPROVED' or 'REJECTED'.")

    chain_hash = commit_data.get("chainHash")
    if not chain_hash:
        raise ValueError("Target commit is missing required 'chainHash'.")

    effective_role = role or resolve_local_role(flair_dir, reviewer)
    if effective_role != "Admin":
        raise PermissionError("Permission denied: only repository owner or Admin can approve or reject reviews.")

    policy = load_policy(flair_dir)
    allow_self = bool(policy.get("allow_self_approval", False))

    active_identity = identity
    if active_identity is None:
        identities = load_ssh_agent_identities()
        if identities:
            active_identity = identities[0]

    # Enforce no self-approval (using key fingerprint when signed).
    commit_sig = commit_data.get("localSignature")
    commit_fp = commit_sig.get("keyFingerprint") if isinstance(commit_sig, dict) else None
    if normalized == "APPROVED" and not allow_self and active_identity and commit_fp:
        if _clean_fingerprint(active_identity.fingerprint) == _clean_fingerprint(commit_fp):
            raise PermissionError("Self-approval denied: commit author cannot approve their own change.")

    if eval_result_id:
        ev = find_eval_record(flair_dir, eval_result_id)
        if ev is None:
            raise ValueError(f"Evaluation record '{eval_result_id}' not found.")
        if ev.get("chainHash") != chain_hash:
            raise ValueError(f"Evaluation record '{eval_result_id}' belongs to a different commit.")

    ts = utc_now_iso()
    record: dict[str, Any] = {
        "version": 1,
        "domain": REVIEW_SIGNATURE_DOMAIN,
        "decision": normalized,
        "chainHash": str(chain_hash),
        "commitHash": str(commit_data.get("commitHash")),
        "reviewer": reviewer,
        "role": effective_role,
        "message": message,
        "evalResultId": eval_result_id,
        "createdAt": ts,
    }
    rec_hash = _compute_review_hash(record)
    record["recordHash"] = rec_hash
    record["reviewId"] = rec_hash[:16]

    if active_identity is not None:
        sig_payload = {"domain": REVIEW_SIGNATURE_DOMAIN, "recordHash": rec_hash, "signedAt": ts}
        sig_hex = sign_domain_bytes(canonical_json_bytes(sig_payload), active_identity)
        record["signature"] = {
            "algorithm": "ssh-ed25519",
            "keyFingerprint": active_identity.fingerprint,
            "signature": sig_hex,
            "signedAt": ts,
            "domain": REVIEW_SIGNATURE_DOMAIN,
        }
    else:
        record["signature"] = None

    reviews_dir = get_reviews_dir(flair_dir)
    reviews_dir.mkdir(parents=True, exist_ok=True)
    (reviews_dir / f"{record['reviewId']}.json").write_text(json.dumps(record, indent=2, sort_keys=True), encoding="utf-8")

    append_audit_event(
        flair_dir,
        f"review.{normalized.lower()}",
        actor=reviewer,
        details={
            "reviewId": record["reviewId"],
            "chainHash": str(chain_hash),
            "role": effective_role,
            "evalResultId": eval_result_id,
        },
    )
    return record


def load_tags(flair_dir: Path) -> dict[str, dict[str, Any]]:
    path = get_tags_path(flair_dir)
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return data if isinstance(data, dict) else {}


def save_tags(flair_dir: Path, tags: dict[str, dict[str, Any]]) -> None:
    path = get_tags_path(flair_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(tags, indent=2, sort_keys=True), encoding="utf-8")


def create_tag(
    flair_dir: Path,
    name: str,
    commit_data: dict[str, Any],
    *,
    message: str | None = None,
    sign: bool = False,
    force: bool = False,
    actor: str = "local",
    role: str | None = None,
    identity: SSHAgentIdentity | None = None,
) -> dict[str, Any]:
    clean_name = (name or "").strip()
    if not clean_name or not TAG_NAME_RE.match(clean_name):
        raise ValueError(f"Invalid tag name '{name}'.")

    chain_hash = commit_data.get("chainHash")
    if not chain_hash:
        raise ValueError("Target commit is missing required 'chainHash'.")

    tags = load_tags(flair_dir)
    policy = load_policy(flair_dir)
    protected = set(policy.get("protected_tags") or [])
    effective_role = role or resolve_local_role(flair_dir, actor)
    existed = clean_name in tags

    if existed and not force:
        raise FileExistsError(f"Tag '{clean_name}' already exists. Pass --force to move it.")

    if clean_name in protected:
        if effective_role != "Admin":
            raise PermissionError(f"Tag '{clean_name}' is protected; requires repository owner or Admin role.")
        if not has_approved_review(flair_dir, str(chain_hash)):
            raise PermissionError(
                f"Tag '{clean_name}' is protected; target commit requires an APPROVED review record."
            )

    ts = utc_now_iso()
    tag_obj: dict[str, Any] = {
        "name": clean_name,
        "chainHash": str(chain_hash),
        "commitHash": str(commit_data.get("commitHash")),
        "message": message,
        "createdAt": ts,
        "createdBy": actor,
        "signature": None,
    }

    if sign:
        active_identity = identity
        if active_identity is None:
            identities = load_ssh_agent_identities()
            if not identities:
                raise RuntimeError("Cannot sign tag: no Ed25519 SSH Auth Key available.")
            active_identity = identities[0]
        payload = {
            "domain": TAG_SIGNATURE_DOMAIN,
            "name": clean_name,
            "chainHash": str(chain_hash),
            "signedAt": ts,
        }
        sig_hex = sign_domain_bytes(canonical_json_bytes(payload), active_identity)
        tag_obj["signature"] = {
            "algorithm": "ssh-ed25519",
            "keyFingerprint": active_identity.fingerprint,
            "signature": sig_hex,
            "signedAt": ts,
            "domain": TAG_SIGNATURE_DOMAIN,
        }

    previous_chain = tags[clean_name].get("chainHash") if existed else None
    tags[clean_name] = tag_obj
    save_tags(flair_dir, tags)

    append_audit_event(
        flair_dir,
        "tag.move" if existed else "tag.create",
        actor=actor,
        details={
            "name": clean_name,
            "chainHash": str(chain_hash),
            "previousChainHash": previous_chain,
            "protected": clean_name in protected,
            "signed": bool(tag_obj["signature"]),
        },
    )
    return tag_obj


def delete_tag(
    flair_dir: Path,
    name: str,
    *,
    actor: str = "local",
    role: str | None = None,
) -> None:
    tags = load_tags(flair_dir)
    if name not in tags:
        raise FileNotFoundError(f"Tag '{name}' not found.")

    policy = load_policy(flair_dir)
    protected = set(policy.get("protected_tags") or [])
    effective_role = role or resolve_local_role(flair_dir, actor)
    if name in protected and effective_role != "Admin":
        raise PermissionError(f"Tag '{name}' is protected; requires repository owner or Admin role to delete.")

    removed = tags.pop(name)
    save_tags(flair_dir, tags)
    append_audit_event(
        flair_dir,
        "tag.delete",
        actor=actor,
        details={"name": name, "chainHash": removed.get("chainHash"), "protected": name in protected},
    )


def reconcile_review_record_pointers(flair_dir: Path, commit_hash_map: dict[str, str]) -> None:
    if not commit_hash_map:
        return
    reviews_dir = get_reviews_dir(flair_dir)
    if not reviews_dir.exists():
        return
    for path in reviews_dir.glob("*.json"):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
            old = rec.get("commitHash")
            if old in commit_hash_map:
                rec["commitHash"] = commit_hash_map[old]
                path.write_text(json.dumps(rec, indent=2, sort_keys=True), encoding="utf-8")
        except Exception:
            continue


def reconcile_tag_pointers(flair_dir: Path, commit_hash_map: dict[str, str]) -> None:
    if not commit_hash_map:
        return
    tags = load_tags(flair_dir)
    if not tags:
        return
    changed = False
    for tag in tags.values():
        old = tag.get("commitHash")
        if old in commit_hash_map:
            tag["commitHash"] = commit_hash_map[old]
            changed = True
    if changed:
        save_tags(flair_dir, tags)


def check_push_policy(
    flair_dir: Path,
    commits_to_push: list[tuple[dict[str, Any], Path]],
    target_branch_name: str,
) -> tuple[bool, str]:
    """Verify commit integrity and advisory local ``policy.yaml`` gates prior to push."""
    if not commits_to_push:
        return True, ""

    policy = load_policy(flair_dir)
    require_sig = bool(policy.get("require_signature"))
    require_eval = bool(policy.get("require_eval"))
    require_indep_eval = bool(policy.get("require_independent_eval"))
    require_sandbox = bool(policy.get("require_sandbox"))
    protected_branches = set(policy.get("protected_branches") or [])
    branch_protected = target_branch_name in protected_branches

    all_evals = load_all_eval_records(flair_dir)

    for c_data, _ in commits_to_push:
        c_hash = str(c_data.get("commitHash") or "unknown")[:12]

        # Always verify chainHash & localSignature if present (catches tampered commits even without policy.yaml).
        if c_data.get("chainHash"):
            ch_ok, ch_reason = verify_commit_chain_hash(c_data)
            if not ch_ok:
                return False, f"Commit {c_hash}: {ch_reason}"
        elif require_sig or require_eval or require_sandbox or branch_protected:
            return False, f"Commit {c_hash}: missing required 'chainHash'"

        sig_status, sig_detail = verify_commit_local_signature(c_data, flair_dir)
        if sig_status == "invalid":
            return False, f"Commit {c_hash}: invalid signature ({sig_detail})"
        if sig_status == "unsigned" and require_sig:
            return False, f"Commit {c_hash}: policy requires signed commits (require_signature: true)"

        c_chain = str(c_data.get("chainHash") or "")
        if require_eval or require_indep_eval or require_sandbox:
            matching_evals = [
                r for r in all_evals
                if r.get("chainHash") == c_chain and r.get("gatesPassed", True)
            ]
            if not matching_evals:
                return False, f"Commit {c_hash}: policy requires a passing Evaluation Record"
            if require_sandbox:
                has_strict = any(
                    isinstance(ev.get("sandbox"), dict) and ev["sandbox"].get("isolationLevel") == "strict"
                    for ev in matching_evals
                )
                if not has_strict:
                    return False, f"Commit {c_hash}: policy requires an Evaluation Record run in a strict sandbox (require_sandbox: true)"
            if require_indep_eval:
                has_indep = False
                for ev in matching_evals:
                    ok, tier, _ = verify_eval_record_static(ev, c_data, flair_dir)
                    if ok and tier == "evaluated-independent":
                        has_indep = True
                        break
                if not has_indep:
                    return False, f"Commit {c_hash}: policy requires an evaluated-independent Evaluation Record"

    if branch_protected:
        tip_data = commits_to_push[-1][0]
        tip_chain = str(tip_data.get("chainHash") or "")
        if not has_approved_review(flair_dir, tip_chain):
            return False, f"Protected branch '{target_branch_name}' requires an APPROVED review on tip commit."

    return True, ""
