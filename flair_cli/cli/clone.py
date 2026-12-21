"""
Clone command: clone a remote repository to local directory with atomic
checkpoint + parent-chained delta reconstruction and dual-hash verification (ADR 0011).
"""
from __future__ import annotations

import json
import re
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx
import typer
from rich.console import Console

from ..api import client as api_client
from .utils.artifact_codec import (
    ARTIFACT_ENCODING_DELTA,
    ARTIFACT_ENCODING_FULL,
    artifact_extension_for_codec,
    validate_artifact_encoding,
)
from .utils.errors import handle_cli_exception
from .utils.param_io import _save_numpy_params, _save_pytorch_params
from .utils.reconstruction import reconstruct_and_verify_chain

app = typer.Typer()
console = Console()


def _ensure_ext(ext: str) -> str:
    ext = ext or ""
    return ext if ext.startswith(".") else f".{ext}" if ext else ""


def _sanitize_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]", "_", name)


def _download_file(url: str, target_path: Path):
    target_path.parent.mkdir(parents=True, exist_ok=True)
    with httpx.stream("GET", url, timeout=120) as resp:
        resp.raise_for_status()
        with open(target_path, "wb") as f:
            for chunk in resp.iter_bytes(chunk_size=8192):
                f.write(chunk)


def _select_branch(
    branches: list[dict[str, Any]],
    repo_info: dict[str, Any],
    branch: str | None,
    branch_hash: str | None,
) -> dict[str, Any] | None:
    if branch and branch_hash:
        console.print("[red]Provide either --branch or --branch-hash, not both.[/red]")
        raise typer.Exit(code=1)

    if branch_hash:
        selected = next((b for b in branches if b.get("branchHash") == branch_hash), None)
        if not selected:
            console.print(f"[red]Branch with hash '{branch_hash}' not found.[/red]")
            raise typer.Exit(code=1)
        return selected

    if branch:
        selected = next((b for b in branches if b.get("name") == branch), None)
        if not selected:
            console.print(f"[red]Branch named '{branch}' not found.[/red]")
            raise typer.Exit(code=1)
        return selected

    default_hash = repo_info.get("defaultBranchHash")
    if default_hash:
        selected = next((b for b in branches if b.get("branchHash") == default_hash), None)
        if selected:
            return selected
    return branches[0] if branches else None


def _resolve_commit_chain(selected_branch: dict[str, Any]) -> list[dict[str, Any]]:
    """Build chronological ``[CHECKPOINT, DELTA, ...]`` commit list from branch clone payload.

    Uses ``selected_branch["commitChain"]`` when provided by FlairHub, or traverses
    ``previousCommitHash`` pointers inside ``selected_branch["commits"]`` / ``latestCommit``.
    """
    explicit_chain = selected_branch.get("commitChain")
    if isinstance(explicit_chain, list) and explicit_chain:
        return list(explicit_chain)

    latest_commit = selected_branch.get("latestCommit")
    if not isinstance(latest_commit, dict) or not latest_commit:
        return []

    by_hash: dict[str, dict[str, Any]] = {}
    for c in selected_branch.get("commits") or []:
        if isinstance(c, dict) and c.get("commitHash"):
            by_hash[c["commitHash"]] = c
    if latest_commit.get("commitHash"):
        by_hash[latest_commit["commitHash"]] = latest_commit

    reversed_chain: list[dict[str, Any]] = []
    current: dict[str, Any] | None = latest_commit
    visited: set[str] = set()

    while current is not None:
        chash = str(current.get("commitHash") or "")
        if chash and chash in visited:
            raise ValueError(f"Cycle detected in remote commit chain at {chash[:12]}.")
        if chash:
            visited.add(chash)

        encoding = validate_artifact_encoding(current)
        reversed_chain.append(current)
        if encoding == ARTIFACT_ENCODING_FULL:
            break

        parent_hash = current.get("previousCommitHash")
        if not parent_hash or parent_hash == "_GENESIS_COMMIT_":
            raise ValueError(
                f"Delta commit {chash[:12]} has no ancestor CHECKPOINT in clone payload."
            )
        parent = by_hash.get(parent_hash)
        if parent is None:
            raise ValueError(
                f"Missing ancestor commit {parent_hash[:12]} needed to reconstruct {chash[:12]}."
            )
        current = parent

    reversed_chain.reverse()
    return reversed_chain


def _artifact_uri_and_ext(commit_meta: dict[str, Any]) -> tuple[str | None, str]:
    params_obj = (commit_meta.get("params") or {})
    ipfs_obj = params_obj.get("ipfsObject") if isinstance(params_obj, dict) else None
    uri = (ipfs_obj or {}).get("uri") if isinstance(ipfs_obj, dict) else None
    ext = _ensure_ext((ipfs_obj or {}).get("extension") or "") if isinstance(ipfs_obj, dict) else ""
    if not ext:
        codec = commit_meta.get("codec")
        if codec:
            ext = artifact_extension_for_codec(codec)
    return uri, ext


def _clone_and_reconstruct_branch(
    selected_branch: dict[str, Any],
    flair_dir: Path,
    framework: str,
) -> None:
    """Download checkpoint + ordered delta chain atomically, verify hashes, and save state."""
    chain = _resolve_commit_chain(selected_branch)
    if not chain:
        return

    branch_name = selected_branch.get("name") or "unknown"
    console.print(f"[dim]Fetching commit chain for {branch_name} ({len(chain)} commit(s))...[/dim]")

    # Validate encodings up front before downloading any binaries.
    for meta in chain:
        validate_artifact_encoding(meta)

    if chain[0].get("artifactEncoding") != ARTIFACT_ENCODING_FULL:
        raise ValueError("Commit chain root must have artifactEncoding='FULL_PARAMETERS'.")

    with tempfile.TemporaryDirectory() as staging_str:
        staging_dir = Path(staging_str)
        downloaded_entries: list[tuple[dict[str, Any], Path]] = []

        for idx, commit_meta in enumerate(chain):
            chash = str(commit_meta.get("commitHash") or f"commit-{idx}")
            uri, ext = _artifact_uri_and_ext(commit_meta)
            if not uri:
                raise ValueError(f"Missing artifact download URI for commit {chash[:12]}.")

            base_name = "checkpoint" if idx == 0 else f"delta_{idx}"
            target_file = staging_dir / f"{base_name}{ext}"
            _download_file(uri, target_file)
            downloaded_entries.append((commit_meta, target_file))

        console.print("[dim]Verifying artifact integrity and reconstructing model...[/dim]")
        reconstructed_params = reconstruct_and_verify_chain(
            downloaded_entries,
            framework=framework,
            info=lambda msg: console.print(f"  [dim]{msg}[/dim]"),
        )

        # Atomic commit: only write working params and local commit metadata after verification passes.
        out_ext = ".pt" if framework == "pytorch" else ".npz"
        final_params_path = flair_dir / ".params" / f"params{out_ext}"
        tmp_params_path = flair_dir / ".params" / f".params.tmp{out_ext}"

        save_fn = _save_pytorch_params if framework == "pytorch" else _save_numpy_params
        if not save_fn(reconstructed_params, tmp_params_path):
            tmp_params_path.unlink(missing_ok=True)
            raise RuntimeError("Failed to save reconstructed parameters.")
        tmp_params_path.replace(final_params_path)

        # Persist reconstructed chain metadata locally for inspection/log/diff.
        local_commits_dir = flair_dir / ".local_commits"
        local_commits_dir.mkdir(exist_ok=True)
        for commit_meta, artifact_path in downloaded_entries:
            chash = str(commit_meta.get("commitHash") or "")
            if not chash:
                continue
            commit_dir = local_commits_dir / chash
            commit_dir.mkdir(parents=True, exist_ok=True)
            enc = commit_meta.get("artifactEncoding")
            stored_meta = dict(commit_meta)
            if enc == ARTIFACT_ENCODING_DELTA:
                delta_dir = commit_dir / ".delta_params"
                delta_dir.mkdir(exist_ok=True)
                dest = delta_dir / artifact_path.name
                dest.write_bytes(artifact_path.read_bytes())
                stored_meta["deltaParams"] = {
                    "file": artifact_path.name,
                    "hash": commit_meta.get("paramHash"),
                    "previousCommitHash": commit_meta.get("previousCommitHash"),
                    "codec": commit_meta.get("codec"),
                    "compressionMode": commit_meta.get("compressionMode"),
                    "deltaEncoding": commit_meta.get("deltaEncoding"),
                    "artifactEncoding": ARTIFACT_ENCODING_DELTA,
                    "artifactFormatVersion": commit_meta.get("artifactFormatVersion"),
                    "parameterDtype": commit_meta.get("parameterDtype"),
                }
            else:
                dest = commit_dir / artifact_path.name
                dest.write_bytes(artifact_path.read_bytes())
                params_section = dict(commit_meta.get("params") or {})
                params_section["compressed"] = {
                    "file": artifact_path.name,
                    "hash": commit_meta.get("paramHash"),
                    "codec": commit_meta.get("codec"),
                    "compressionMode": commit_meta.get("compressionMode"),
                    "deltaEncoding": commit_meta.get("deltaEncoding"),
                    "artifactEncoding": ARTIFACT_ENCODING_FULL,
                    "artifactFormatVersion": commit_meta.get("artifactFormatVersion"),
                    "parameterDtype": commit_meta.get("parameterDtype"),
                }
                stored_meta["params"] = params_section

            with open(commit_dir / "commit.json", "w", encoding="utf-8") as cf:
                json.dump(stored_meta, cf, indent=2)

    console.print("[green]✓ All artifact hashes verified and model reconstructed.[/green]")


@app.command()
def clone(
    repo_hash: str = typer.Argument(..., help="Repository hash"),
    target_dir: str = typer.Option(None, "--target-dir", "-C", help="Target directory (defaults to repo name)"),
    branch: str = typer.Option(None, "--branch", help="Branch name to download artifacts for"),
    branch_hash: str = typer.Option(None, "--branch-hash", help="Branch hash to download artifacts for"),
):
    """Clone a remote repository to local directory.

    Examples:
        flair clone <repo_hash>
        flair clone <repo_hash> --target-dir ./my-repo
        flair clone <repo_hash> --branch main
        flair clone <repo_hash> --branch-hash 123e4567
    """
    try:
        clone_data = api_client.clone_repository(repo_hash)

        repo_info = clone_data.get("repo", {})
        branches = clone_data.get("branches", [])

        repo_name = repo_info.get("name")
        repo_hash_returned = repo_info.get("hash")

        if not repo_name or not repo_hash_returned:
            console.print("[red]Invalid repository data from backend[/red]")
            raise typer.Exit(code=1)

        local_dir = Path(target_dir) if target_dir else Path.cwd() / repo_name
        if local_dir.exists():
            console.print(f"[red]Directory already exists: {local_dir}[/red]")
            raise typer.Exit(code=1)

        selected_branch = _select_branch(branches, repo_info, branch, branch_hash)

        # Create directory structure
        local_dir.mkdir(parents=True, exist_ok=True)
        flair_dir = local_dir / ".flair"
        flair_dir.mkdir(exist_ok=True)
        (flair_dir / ".params").mkdir(exist_ok=True)
        (flair_dir / ".prev_params").mkdir(exist_ok=True)

        repo_data = {
            "name": repo_info.get("name"),
            "hash": repo_info.get("hash"),
            "id": repo_info.get("hash"),
            "owner": repo_info.get("owner"),
            "metadata": repo_info.get("metadata"),
            "baseModel": repo_info.get("baseModel"),
            "createdAt": repo_info.get("createdAt"),
            "updatedAt": repo_info.get("updatedAt"),
        }
        with open(flair_dir / "repo.json", "w", encoding="utf-8") as f:
            json.dump(repo_data, f, indent=2)

        with open(flair_dir / "branches.json", "w", encoding="utf-8") as f:
            json.dump(branches, f, indent=2)

        if selected_branch:
            latest_commit = selected_branch.get("latestCommit") or {}
            head_data = {
                "currentBranch": selected_branch.get("name"),
                "branchHash": selected_branch.get("branchHash"),
                "description": selected_branch.get("description"),
                "previousCommit": latest_commit.get("commitHash"),
            }
            with open(flair_dir / "HEAD", "w", encoding="utf-8") as f:
                json.dump(head_data, f, indent=2)

        flairignore = local_dir / ".flairignore"
        flairignore.write_text("__pycache__/\n*.pyc\n.DS_Store\n.env\nnode_modules/\n", encoding="utf-8")

        base_model = repo_info.get("baseModel")
        if base_model and base_model.get("uri"):
            ext = _ensure_ext(base_model.get("extension") or "")
            target = local_dir / f"base_model{ext if ext else ''}"
            console.print("\n[dim]Downloading base model...[/dim]")
            _download_file(base_model["uri"], target)
            size_mb = target.stat().st_size / (1024 * 1024)
            console.print(f"✓ Base model saved to {target.name} ({size_mb:.2f} MB)", style="green")

        framework = (
            (repo_info.get("metadata") or {}).get("framework")
            or repo_info.get("framework")
            or "pytorch"
        ).lower()

        if selected_branch:
            try:
                _clone_and_reconstruct_branch(selected_branch, flair_dir, framework)
            except Exception:
                shutil.rmtree(local_dir, ignore_errors=True)
                raise

        console.print("✓ Repository cloned successfully!", style="green")
        console.print(f"  Name: {repo_name}")
        console.print(f"  Owner: {repo_info.get('owner')}")
        console.print(f"  Location: {local_dir}")
        console.print(f"  Branches: {len(branches)}")

        if branches:
            console.print("\n[dim]Branches:[/dim]")
            for b in branches:
                latest_commit = b.get("latestCommit")
                if latest_commit:
                    console.print(f"  • {b.get('name')} @ {latest_commit.get('commitHash', 'N/A')[:8]}")
                else:
                    console.print(f"  • {b.get('name')} (empty)")

        console.print("\nTo get started:")
        console.print(f"  cd {local_dir}")
        console.print("  flair status")

    except typer.Exit:
        raise
    except Exception as e:
        handle_cli_exception(e, context="Repository clone", endpoint="/repo/hash/clone")
