"""Verify command: check chainHash integrity, local signatures, and reconstructed weights."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

import typer
from rich.console import Console

from ..api import client as api_client
from .utils.artifact_codec import compute_file_sha256, select_upload_artifact
from .utils.chain_hash import (
    GENESIS_COMMIT_HASH,
    load_policy,
    resolve_commit_artifact_hash,
    verify_commit_chain_hash,
    verify_commit_local_signature,
)
from .utils.local_commits import (
    _get_all_local_commits,
    _get_commit_by_hash,
    _get_flair_dir,
    _get_head_info,
    _is_commit_complete,
)
from .utils.reconstruction import reconstruct_and_verify_chain
from .utils.repo_state import _load_repo_hash

console = Console()


def _resolve_target_commit(ref: Optional[str], flair_dir: Path) -> tuple[dict[str, Any], Path] | None:
    """Resolve HEAD, branch name, or commit hash/prefix to a local commit."""
    if not ref or ref == "HEAD":
        head = _get_head_info() or {}
        head_hash = head.get("latestCommitHash") or head.get("previousCommit")
        if not head_hash or head_hash == GENESIS_COMMIT_HASH:
            return None
        return _get_commit_by_hash(head_hash)

    # Exact hash / directory match first.
    direct = _get_commit_by_hash(ref)
    if direct:
        return direct

    # Branch name lookup in .flair/branches.json.
    branches_file = flair_dir / "branches.json"
    if branches_file.exists():
        try:
            branches = json.loads(branches_file.read_text(encoding="utf-8"))
            for branch in branches:
                if branch.get("name") == ref:
                    latest = branch.get("latestCommit") or {}
                    b_hash = latest.get("commitHash") or branch.get("latestCommitHash")
                    if b_hash:
                        return _get_commit_by_hash(b_hash)
        except Exception:
            pass

    # Unique prefix match across local commits.
    matches = []
    for c_data, c_dir in _get_all_local_commits():
        c_hash = str(c_data.get("commitHash") or "")
        chain_hash = str(c_data.get("chainHash") or "")
        if c_hash.startswith(ref) or (chain_hash and chain_hash.startswith(ref)):
            matches.append((c_data, c_dir))
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous ref '{ref}' matched {len(matches)} local commits.")
    return None


def _collect_lineage(target_commit_hash: str) -> list[tuple[dict[str, Any], Path]]:
    """Collect commits from genesis (or earliest reachable ancestor) to target (oldest first)."""
    chain: list[tuple[dict[str, Any], Path]] = []
    current = target_commit_hash
    visited: set[str] = set()

    while current and current != GENESIS_COMMIT_HASH:
        if current in visited:
            raise ValueError(f"Cycle detected in commit history at {current[:16]}...")
        visited.add(current)

        result = _get_commit_by_hash(current)
        if not result:
            raise ValueError(f"Missing ancestor commit {current[:16]}... required for verification.")
        c_data, c_dir = result
        chain.append((c_data, c_dir))
        current = c_data.get("previousCommitHash")

    chain.reverse()
    return chain


def _infer_framework(commit_data: dict[str, Any], commit_dir: Path) -> str:
    params_info = commit_data.get("params") or {}
    fw = params_info.get("framework") or commit_data.get("architecture")
    if fw:
        fw_lower = str(fw).lower()
        if fw_lower in ("pytorch", "torch"):
            return "pytorch"
        if fw_lower in ("numpy", "tensorflow", "onnx"):
            return "numpy"
    raw_file = params_info.get("file")
    if raw_file and Path(raw_file).suffix.lower() in (".pt", ".pth"):
        return "pytorch"
    if list(commit_dir.rglob("*.pt*")):
        return "pytorch"
    return "numpy"


def _verify_commit_parameters(commit_data: dict[str, Any], commit_dir: Path) -> tuple[bool, str]:
    """Verify wire artifact SHA-256 and full checkpoint-chain reconstruction hash."""
    selected = select_upload_artifact(commit_data, commit_dir)
    if selected is None:
        return False, "upload artifact missing on disk"
    artifact_path, _ = selected

    expected_artifact_hash = resolve_commit_artifact_hash(commit_data)
    if expected_artifact_hash:
        actual_artifact_hash = compute_file_sha256(artifact_path)
        if actual_artifact_hash != expected_artifact_hash:
            return (
                False,
                f"artifact hash mismatch (recorded {expected_artifact_hash[:16]}..., got {actual_artifact_hash[:16]}...)",
            )

    # Reconstruct from nearest CHECKPOINT ancestor and verify reconstructedParamHash.
    lineage = _collect_lineage(str(commit_data["commitHash"]))
    checkpoint_idx = None
    for idx in range(len(lineage) - 1, -1, -1):
        if lineage[idx][0].get("commitType") == "CHECKPOINT":
            checkpoint_idx = idx
            break
    if checkpoint_idx is None:
        return False, "no ancestor CHECKPOINT commit found for parameter reconstruction"

    chain_entries: list[tuple[dict[str, Any], Path]] = []
    for entry_data, entry_dir in lineage[checkpoint_idx:]:
        entry_selected = select_upload_artifact(entry_data, entry_dir)
        if entry_selected is None:
            return False, f"artifact missing for ancestor {str(entry_data.get('commitHash'))[:16]}..."
        e_path, _ = entry_selected
        meta = dict(entry_data)
        expected_hash = resolve_commit_artifact_hash(entry_data)
        if expected_hash:
            meta["paramHash"] = expected_hash
        chain_entries.append((meta, e_path))

    framework = _infer_framework(commit_data, commit_dir)
    try:
        reconstruct_and_verify_chain(chain_entries, framework=framework)
    except Exception as exc:
        return False, str(exc)

    return True, "parameters verified"


def _verify_single_commit(
    commit_data: dict[str, Any],
    commit_dir: Path,
    flair_dir: Path,
    *,
    require_signature: bool,
    commits_by_hash: dict[str, dict[str, Any]],
) -> tuple[bool, list[str], str | None]:
    """Verify one commit. Returns ``(ok, warnings, failure_reason)``."""
    warnings: list[str] = []

    # 1. chainHash integrity (no legacy fallback per ADR 0014).
    ch_ok, ch_reason = verify_commit_chain_hash(commit_data)
    if not ch_ok:
        return False, warnings, ch_reason

    # 2. Parent chainHash continuity.
    prev_hash = commit_data.get("previousCommitHash")
    prev_chain = commit_data.get("previousCommitChainHash")
    if not prev_hash or prev_hash == GENESIS_COMMIT_HASH:
        if prev_chain != GENESIS_COMMIT_HASH:
            return False, warnings, f"genesis commit has invalid previousCommitChainHash: {prev_chain!r}"
    else:
        parent = commits_by_hash.get(prev_hash)
        if parent is None:
            res = _get_commit_by_hash(prev_hash)
            parent = res[0] if res else None
        if parent is None:
            return False, warnings, f"parent commit {prev_hash[:16]}... missing locally"
        parent_chain = parent.get("chainHash")
        if not parent_chain:
            return False, warnings, f"parent commit {prev_hash[:16]}... missing chainHash"
        if prev_chain != parent_chain:
            return (
                False,
                warnings,
                f"previousCommitChainHash mismatch (expected parent {parent_chain[:16]}..., got {str(prev_chain)[:16]}...)",
            )

    # 3. Merged parent chainHash continuity (if merge checkpoint).
    merged_hashes = commit_data.get("mergedParentHashes")
    merged_chains = commit_data.get("mergedParentChainHashes")
    if merged_hashes:
        expected_merged_chains: list[str] = []
        for mp in merged_hashes:
            mp_data = commits_by_hash.get(mp)
            if mp_data is None:
                res = _get_commit_by_hash(mp)
                mp_data = res[0] if res else None
            if mp_data is None:
                return False, warnings, f"merged parent {mp[:16]}... missing locally"
            mp_chain = mp_data.get("chainHash")
            if not mp_chain:
                return False, warnings, f"merged parent {mp[:16]}... missing chainHash"
            expected_merged_chains.append(mp_chain)
        if sorted(expected_merged_chains) != sorted(merged_chains or []):
            return False, warnings, "mergedParentChainHashes do not match merged parent commits"

    # 4. Local Commit Signature verification.
    sig_status, sig_detail = verify_commit_local_signature(commit_data, flair_dir)
    if sig_status == "invalid":
        return False, warnings, f"signature verification failed: {sig_detail}"
    if sig_status == "unsigned":
        if require_signature:
            return False, warnings, "commit is unsigned (policy requires signatures)"
        warnings.append("unsigned")

    # 5. Artifact hash + checkpoint-chain reconstruction check.
    params_ok, params_reason = _verify_commit_parameters(commit_data, commit_dir)
    if not params_ok:
        return False, warnings, params_reason

    return True, warnings, None


def verify(
    ref: Optional[str] = None,
    all_commits: bool = False,
    remote: bool = False,
) -> None:
    """Verify hash chain, local signatures, and reconstructed parameters."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    try:
        policy = load_policy(flair_dir)
    except ValueError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)

    require_signature = bool(policy.get("require_signature"))

    commits_to_check: list[tuple[dict[str, Any], Path]] = []
    try:
        if all_commits:
            commits_to_check = [
                (c_data, c_dir)
                for c_data, c_dir in _get_all_local_commits()
                if _is_commit_complete(c_data, c_dir)
            ]
        else:
            target = _resolve_target_commit(ref, flair_dir)
            if target is None:
                console.print(f"[yellow]No commit found for ref '{ref or 'HEAD'}'.[/yellow]")
                raise typer.Exit(code=1)
            commits_to_check = _collect_lineage(str(target[0]["commitHash"]))
    except ValueError as exc:
        console.print(f"[red]✗ Verification failed: {exc}[/red]")
        raise typer.Exit(code=1)

    if not commits_to_check:
        console.print("[yellow]No finalized commits to verify.[/yellow]")
        raise typer.Exit(code=0)

    commits_by_hash = {str(c_data.get("commitHash")): c_data for c_data, _ in commits_to_check}
    unsigned_count = 0

    for c_data, c_dir in commits_to_check:
        c_hash = str(c_data.get("commitHash") or "unknown")
        ok, warnings, reason = _verify_single_commit(
            c_data,
            c_dir,
            flair_dir,
            require_signature=require_signature,
            commits_by_hash=commits_by_hash,
        )
        if not ok:
            console.print(f"[red]✗ Verification failed at commit {c_hash[:16]}...[/red]")
            console.print(f"  Reason: {reason}")
            raise typer.Exit(code=1)
        if "unsigned" in warnings:
            unsigned_count += 1

    if remote:
        repo_hash = _load_repo_hash()
        head_info = _get_head_info() or {}
        branch_name = head_info.get("currentBranch")
        local_head = head_info.get("latestCommitHash") or head_info.get("previousCommit")
        if not repo_hash or not branch_name:
            console.print("[red]✗ --remote check failed: repository or branch metadata missing.[/red]")
            raise typer.Exit(code=1)
        try:
            branch_data = api_client.get_branch_by_name(repo_hash, branch_name)
            latest = (branch_data or {}).get("latestCommit") or {}
            remote_head = latest.get("commitHash") or (branch_data or {}).get("latestCommitHash")
        except Exception as exc:
            console.print(f"[red]✗ --remote check failed: could not query FlairHub: {exc}[/red]")
            raise typer.Exit(code=1)
        if remote_head and local_head != remote_head:
            console.print("[red]✗ Remote head mismatch[/red]")
            console.print(f"  Local HEAD:  {str(local_head)[:16]}...")
            console.print(f"  Remote HEAD: {str(remote_head)[:16]}...")
            raise typer.Exit(code=1)

    console.print(f"[green]✓ Verified {len(commits_to_check)} commit(s)[/green]")
    if unsigned_count:
        console.print(f"[yellow]  Note: {unsigned_count} commit(s) unsigned (policy allows unsigned).[/yellow]")
