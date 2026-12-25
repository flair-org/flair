"""
Commit command: Finalize commit.json with message, commit type, lossless compression,
parent-chained delta computation, dual-hash provenance, and safe local cleanup (ADR 0011).
"""
from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

import typer
from rich.console import Console

from .utils.architecture import ArchitectureMismatch, compute_architecture_hash, resolve_commit_type
from .utils.artifact_codec import (
    ARTIFACT_ENCODING_DELTA,
    ARTIFACT_ENCODING_FULL,
    ARTIFACT_FORMAT_VERSION,
    COMPRESSION_MODE_LOSSLESS,
    DELTA_ENCODING_DENSE,
    compress_artifact_file,
    compute_file_sha256,
)
from .utils.basemodel_staging import get_staged_basemodel, is_basemodel_pushed_locally
from .utils.canonical_tensor_hash import compute_reconstructed_param_hash, infer_parameter_dtype
from .utils.class_space import compute_class_space_hash
from .utils.local_commits import _get_commit_by_hash, _get_head_info, _get_latest_local_commit
from .utils.param_io import _load_numpy_params as _shared_load_numpy_params
from .utils.param_io import _load_pytorch_params as _shared_load_pytorch_params
from .utils.param_io import _save_numpy_params as _shared_save_numpy_params
from .utils.param_io import _save_pytorch_params as _shared_save_pytorch_params
from .utils.reconstruction import _reconstruct_params_from_checkpoint as _shared_reconstruct_params_from_checkpoint

app = typer.Typer()
console = Console()

DEFAULT_MAX_DELTA_CHAIN_LENGTH = 10
DEFAULT_DELTA_SIZE_RATIO_THRESHOLD = 0.80


def _warn_param_io(message: str):
    console.print(f"[yellow]Warning: {message}[/yellow]")


def _load_pytorch_params(file_path: Path):
    return _shared_load_pytorch_params(file_path, warn=_warn_param_io)


def _load_numpy_params(file_path: Path):
    return _shared_load_numpy_params(file_path, warn=_warn_param_io)


def _save_pytorch_params(params, file_path: Path) -> bool:
    return _shared_save_pytorch_params(params, file_path, warn=_warn_param_io)


def _save_numpy_params(params: dict, file_path: Path) -> bool:
    return _shared_save_numpy_params(params, file_path, warn=_warn_param_io)


def _load_checkpoint_policy() -> tuple[int, float]:
    """Load automatic checkpoint promotion thresholds from ``config.yaml``."""
    max_chain = DEFAULT_MAX_DELTA_CHAIN_LENGTH
    ratio_threshold = DEFAULT_DELTA_SIZE_RATIO_THRESHOLD
    settings_file = Path.cwd() / "config.yaml"
    if not settings_file.exists():
        return max_chain, ratio_threshold

    try:
        for line in settings_file.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or ":" not in stripped:
                continue
            key, raw_value = stripped.split(":", 1)
            key = key.strip()
            raw_value = raw_value.strip()
            if key == "maxDeltaChainLength":
                parsed = int(raw_value)
                if parsed >= 1:
                    max_chain = parsed
            elif key == "deltaSizeRatioThreshold":
                parsed_f = float(raw_value)
                if 0.0 < parsed_f <= 1.0:
                    ratio_threshold = parsed_f
    except Exception:
        pass

    return max_chain, ratio_threshold


def _delta_chain_length_since_checkpoint(previous_commit_hash: str | None) -> int:
    """Count consecutive DELTA commits back to the nearest ancestor CHECKPOINT."""
    count = 0
    current = previous_commit_hash
    visited: set[str] = set()
    while current and current != "_GENESIS_COMMIT_" and current not in visited:
        visited.add(current)
        result = _get_commit_by_hash(current)
        if not result:
            break
        commit_data, _ = result
        if commit_data.get("commitType") == "CHECKPOINT":
            break
        count += 1
        current = commit_data.get("previousCommitHash")
    return count


def _is_genesis_commit() -> bool:
    """Check if this is the first commit in the repository."""
    head_info = _get_head_info()
    if not head_info:
        return True
    if head_info.get("previousCommit") == "_GENESIS_COMMIT_":
        return True
    return False


def _compute_pytorch_delta(
    current_params,
    previous_params,
    current_architecture_hash: str | None = None,
    previous_architecture_hash: str | None = None,
) -> dict | None:
    """Compute delta between current and previous PyTorch parameters."""
    try:
        if current_architecture_hash and previous_architecture_hash:
            if current_architecture_hash != previous_architecture_hash:
                raise ArchitectureMismatch("Architecture changed; delta computation is not allowed.")

        delta = {}
        for key in current_params.keys():
            if key in previous_params:
                delta[key] = current_params[key] - previous_params[key]
            else:
                delta[key] = current_params[key]
        return delta
    except ArchitectureMismatch:
        raise
    except Exception as e:
        console.print(f"[yellow]Warning: Failed to compute PyTorch delta: {e}[/yellow]")
        return None


def _compute_numpy_delta(
    current_params: dict,
    previous_params: dict,
    current_architecture_hash: str | None = None,
    previous_architecture_hash: str | None = None,
) -> dict | None:
    """Compute delta between current and previous NumPy parameters."""
    try:
        if current_architecture_hash and previous_architecture_hash:
            if current_architecture_hash != previous_architecture_hash:
                raise ArchitectureMismatch("Architecture changed; delta computation is not allowed.")

        delta = {}
        for key in current_params.keys():
            if key in previous_params:
                delta[key] = current_params[key] - previous_params[key]
            else:
                delta[key] = current_params[key]
        return delta
    except ArchitectureMismatch:
        raise
    except Exception as e:
        console.print(f"[yellow]Warning: Failed to compute NumPy delta: {e}[/yellow]")
        return None


def _reconstruct_params_from_checkpoint(target_commit_hash: str, framework: str) -> tuple[dict, str] | None:
    """Reconstruct parameters by traversing back to checkpoint and applying deltas."""
    return _shared_reconstruct_params_from_checkpoint(
        target_commit_hash,
        framework,
        info=lambda msg: console.print(f"[dim]{msg}[/dim]") if not msg.startswith("✓") else console.print(f"[green]{msg}[/green]"),
        warn=lambda msg: console.print(f"[yellow]Warning: {msg}[/yellow]"),
        include_checkpoint_hash=True,
    )


def _get_previous_full_params(previous_commit_hash: str, framework: str) -> dict | None:
    """Get or reconstruct previous commit's full parameters."""
    if previous_commit_hash == "_GENESIS_COMMIT_":
        return None

    commit_result = _get_commit_by_hash(previous_commit_hash)
    if not commit_result:
        console.print(f"[yellow]Warning: Previous commit {previous_commit_hash[:16]}... not found[/yellow]")
        return None

    commit_data, commit_dir = commit_result

    params_info = commit_data.get("params")
    if params_info and params_info.get("file"):
        params_file = commit_dir / params_info["file"]
        if params_file.exists():
            console.print("[dim]Loading previous full params[/dim]")
            if framework == "pytorch":
                return _load_pytorch_params(params_file)
            return _load_numpy_params(params_file)

    console.print("[dim]Previous commit full params not found, reconstructing...[/dim]")
    result = _reconstruct_params_from_checkpoint(previous_commit_hash, framework)
    if result:
        reconstructed_params, _ = result
        return reconstructed_params

    return None


def _cleanup_old_full_params() -> int:
    """Delete raw full params from old DELTA commits, keeping only the latest two commits.

    ADR 0011 safety invariant: raw ``params.pt`` / ``params.npz`` is removed only after
    verifying that the commit's compressed delta artifact exists and matches its recorded hash.
    """
    flair_dir = Path.cwd() / ".flair"
    local_commits_dir = flair_dir / ".local_commits"

    if not local_commits_dir.exists():
        return 0

    head_info = _get_head_info()
    if not head_info:
        return 0

    all_commits = sorted(local_commits_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True)
    if len(all_commits) < 3:
        return 0

    cleaned_count = 0

    for commit_dir in all_commits[2:]:
        commit_file = commit_dir / "commit.json"
        if not commit_file.exists():
            continue

        with open(commit_file, "r", encoding="utf-8") as f:
            commit_data = json.load(f)

        if commit_data.get("commitType") != "DELTA":
            continue

        # Verify compressed delta exists and matches its hash before removing raw params.
        delta_info = commit_data.get("deltaParams")
        if not isinstance(delta_info, dict) or not delta_info.get("file"):
            continue
        delta_file = commit_dir / ".delta_params" / delta_info["file"]
        if not delta_file.exists():
            continue
        expected_hash = delta_info.get("hash")
        if expected_hash and compute_file_sha256(delta_file) != expected_hash:
            console.print(
                f"[yellow]Warning: Skipping cleanup for {commit_dir.name[:8]}... (delta hash mismatch)[/yellow]"
            )
            continue

        params_info = commit_data.get("params")
        if params_info and params_info.get("file"):
            params_file = commit_dir / params_info["file"]
            if params_file.exists():
                try:
                    params_file.unlink()
                    cleaned_count += 1
                    console.print(f"[dim]Cleaned full params from {commit_dir.name[:8]}...[/dim]")
                except Exception as e:
                    console.print(f"[yellow]Warning: Failed to delete {params_file}: {e}[/yellow]")

    return cleaned_count


def _compute_file_hash(file_path: Path) -> str:
    """Compute SHA256 hash of a file."""
    return compute_file_sha256(file_path)


def _load_staged_metrics(flair_dir: Path) -> dict | None:
    """Load staged metrics from .flair/metrics.json when present."""
    metrics_file = flair_dir / "metrics.json"
    if not metrics_file.exists():
        return None

    try:
        with open(metrics_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            console.print("[yellow]Warning: .flair/metrics.json is not a JSON object; ignoring staged metrics.[/yellow]")
            return None
        return data
    except Exception as e:
        console.print(f"[yellow]Warning: Failed to read .flair/metrics.json: {e}[/yellow]")
        return None


def _delete_staged_metrics(flair_dir: Path) -> None:
    """Delete staged metrics file after successful commit finalization."""
    metrics_file = flair_dir / "metrics.json"
    if not metrics_file.exists():
        return
    try:
        metrics_file.unlink()
        console.print("[dim]Cleared staged metrics (.flair/metrics.json)[/dim]")
    except Exception as e:
        console.print(f"[yellow]Warning: Commit finalized but failed to delete staged metrics: {e}[/yellow]")


def _load_commit_params(params_file: Path, framework: str):
    if framework == "pytorch":
        return _load_pytorch_params(params_file)
    return _load_numpy_params(params_file)


def _save_commit_params(params, params_file: Path, framework: str) -> bool:
    if framework == "pytorch":
        return _save_pytorch_params(params, params_file)
    return _save_numpy_params(params, params_file)


@app.command()
def finalize(
    message: str = typer.Option("Update model", "-m", "--message", help="Commit message"),
    checkpoint: bool = typer.Option(
        False,
        "--checkpoint",
        help="Force finalizing this commit as a full CHECKPOINT (bypassing DELTA).",
    ),
):
    """Finalize commit.json with message, commit type, lossless compression, and dual hashes.

    - CHECKPOINT: Stores losslessly compressed full parameters (artifactEncoding=FULL_PARAMETERS).
    - DELTA: Computes parent-chained delta, losslessly compresses it, and auto-promotes to
      CHECKPOINT when maxDeltaChainLength or deltaSizeRatioThreshold is reached (ADR 0011).
    """
    try:
        flair_dir = Path.cwd() / ".flair"
        if not flair_dir.exists():
            console.print("[red]Not in a Flair repository. Run 'flair init' first.[/red]")
            raise typer.Exit(code=1)

        latest_commit = _get_latest_local_commit()
        if not latest_commit:
            console.print("[red]No local commits found. Run 'flair add' first.[/red]")
            raise typer.Exit(code=1)

        commit_data, commit_dir = latest_commit
        commit_hash = commit_data.get("commitHash")

        if commit_data.get("params") is None:
            console.print("[red]✗ Missing model parameters.[/red]")
            console.print("[yellow]Run 'flair params create' first.[/yellow]")
            raise typer.Exit(code=1)

        if commit_data.get("message") is not None:
            console.print("[red]✗ This commit has already been finalized.[/red]")
            console.print(f"[yellow]Message: {commit_data.get('message')}[/yellow]")
            console.print("[yellow]To create a new commit, run 'flair add' first.[/yellow]")
            raise typer.Exit(code=1)

        framework = commit_data.get("architecture", "pytorch").lower()
        head_info = _get_head_info()
        previous_commit_hash = (head_info.get("previousCommit") if head_info else None) or "_GENESIS_COMMIT_"

        params_info = commit_data.get("params")
        if not params_info or not params_info.get("file"):
            console.print("[red]✗ Current params info missing[/red]")
            raise typer.Exit(code=1)

        current_params_file = commit_dir / params_info["file"]
        if not current_params_file.exists():
            console.print(f"[red]✗ Current params file not found: {current_params_file}[/red]")
            raise typer.Exit(code=1)

        current_params = _load_commit_params(current_params_file, framework)
        if current_params is None:
            raise typer.Exit(code=1)

        current_architecture_hash = commit_data.get("architectureHash")
        previous_architecture_hash = commit_data.get("previousArchitectureHash")
        architecture_changed = bool(commit_data.get("architectureChanged"))
        current_class_space = commit_data.get("classSpace")
        current_class_space_hash = commit_data.get("classSpaceHash")
        previous_class_space_hash = commit_data.get("previousClassSpaceHash")
        class_space_changed = bool(commit_data.get("classSpaceChanged"))

        if current_class_space_hash is None and isinstance(current_class_space, list) and current_class_space:
            current_class_space_hash = compute_class_space_hash(current_class_space)

        if not current_class_space_hash:
            console.print("[red]✗ Missing class-space metadata on commit.[/red]")
            console.print("[yellow]Run 'flair params create --classes ...' to set class-space contract.[/yellow]")
            raise typer.Exit(code=1)

        if not current_architecture_hash:
            current_architecture_hash = compute_architecture_hash(
                current_params,
                framework=framework,
                metadata={"classSpace": current_class_space, "classSpaceHash": current_class_space_hash},
            )

        if previous_commit_hash and previous_commit_hash != "_GENESIS_COMMIT_" and not previous_architecture_hash:
            previous_commit_result = _get_commit_by_hash(previous_commit_hash)
            if previous_commit_result:
                previous_commit_data, previous_commit_dir = previous_commit_result
                previous_architecture_hash = previous_commit_data.get("architectureHash")
                if not previous_class_space_hash:
                    previous_class_space_hash = previous_commit_data.get("classSpaceHash")
                    previous_class_space = previous_commit_data.get("classSpace")
                    if not previous_class_space_hash and isinstance(previous_class_space, list) and previous_class_space:
                        previous_class_space_hash = compute_class_space_hash(previous_class_space)
                if not previous_architecture_hash:
                    prev_params = _get_previous_full_params(previous_commit_hash, framework)
                    if prev_params is not None:
                        previous_architecture_hash = compute_architecture_hash(
                            prev_params,
                            framework=framework,
                            metadata={
                                "classSpace": previous_class_space,
                                "classSpaceHash": previous_class_space_hash,
                            },
                        )

        if previous_class_space_hash and current_class_space_hash != previous_class_space_hash:
            class_space_changed = True
            architecture_changed = True

        if class_space_changed:
            console.print("[yellow]⚠ Class-space change detected: finalizing as CHECKPOINT.[/yellow]")
            console.print(f"[yellow]  Current class-space hash: {current_class_space_hash[:16]}...[/yellow]")
            if previous_class_space_hash:
                console.print(f"[yellow]  Previous class-space hash: {previous_class_space_hash[:16]}...[/yellow]")

        inferred_commit_type, inferred_architecture_changed = resolve_commit_type(
            current_architecture_hash,
            previous_architecture_hash if previous_commit_hash and previous_commit_hash != "_GENESIS_COMMIT_" else None,
        )
        architecture_changed = architecture_changed or inferred_architecture_changed

        max_chain_len, size_ratio_threshold = _load_checkpoint_policy()
        chain_len = (
            _delta_chain_length_since_checkpoint(previous_commit_hash)
            if previous_commit_hash and previous_commit_hash != "_GENESIS_COMMIT_"
            else 0
        )

        promoted_reason: str | None = None
        if checkpoint:
            commit_type = "CHECKPOINT"
            promoted_reason = "explicit --checkpoint flag"
        elif architecture_changed:
            commit_type = "CHECKPOINT"
            promoted_reason = "architecture/class-space change"
        elif inferred_commit_type == "CHECKPOINT":
            commit_type = "CHECKPOINT"
        elif chain_len >= max_chain_len:
            commit_type = "CHECKPOINT"
            promoted_reason = f"delta chain length reached maxDeltaChainLength ({max_chain_len})"
        else:
            commit_type = "DELTA"

        # Compute CanonicalTensorStreamV1 hash over full uncompressed parameters.
        reconstructed_param_hash = compute_reconstructed_param_hash(current_params)
        parameter_dtype = infer_parameter_dtype(current_params)

        console.print(f"\n[cyan]Finalizing {commit_type} commit...[/cyan]")
        if promoted_reason and commit_type == "CHECKPOINT":
            console.print(f"[yellow]⚠ Promoted to CHECKPOINT ({promoted_reason}).[/yellow]")

        # Compress full parameters when evaluating size ratio or writing a CHECKPOINT.
        full_compressed_meta = compress_artifact_file(
            current_params_file,
            commit_dir,
            artifact_encoding=ARTIFACT_ENCODING_FULL,
            parameter_dtype=parameter_dtype,
            warn=_warn_param_io,
        )

        delta_params_meta = None
        artifact_meta = full_compressed_meta
        artifact_encoding = ARTIFACT_ENCODING_FULL

        if commit_type == "DELTA" and previous_commit_hash and previous_commit_hash != "_GENESIS_COMMIT_":
            console.print(f"[dim]Previous commit: {previous_commit_hash[:16]}...[/dim]")
            previous_params = _get_previous_full_params(previous_commit_hash, framework)
            if previous_params is None:
                console.print("[red]✗ Could not get or reconstruct previous parameters[/red]")
                raise typer.Exit(code=1)

            console.print("[dim]Computing parent-chained delta...[/dim]")
            try:
                if framework == "pytorch":
                    delta_params = _compute_pytorch_delta(
                        current_params,
                        previous_params,
                        current_architecture_hash,
                        previous_architecture_hash,
                    )
                else:
                    delta_params = _compute_numpy_delta(
                        current_params,
                        previous_params,
                        current_architecture_hash,
                        previous_architecture_hash,
                    )
            except ArchitectureMismatch:
                console.print("[yellow]⚠ Architecture mismatch detected; promoting to CHECKPOINT.[/yellow]")
                architecture_changed = True
                commit_type = "CHECKPOINT"
                delta_params = None

            if delta_params is None and not architecture_changed:
                raise typer.Exit(code=1)

            if delta_params is not None:
                delta_base_name = "delta.pt" if framework == "pytorch" else "delta.npz"
                delta_dir = commit_dir / ".delta_params"
                delta_dir.mkdir(exist_ok=True)

                with tempfile.TemporaryDirectory() as tmp_dir:
                    raw_delta_path = Path(tmp_dir) / delta_base_name
                    if not _save_commit_params(delta_params, raw_delta_path, framework):
                        raise typer.Exit(code=1)

                    delta_params_meta = compress_artifact_file(
                        raw_delta_path,
                        delta_dir,
                        artifact_encoding=ARTIFACT_ENCODING_DELTA,
                        parameter_dtype=parameter_dtype,
                        codec=full_compressed_meta["codec"],
                        base_name=delta_base_name,
                    )

                delta_size = delta_params_meta["compressedSize"]
                full_size = max(full_compressed_meta["compressedSize"], 1)
                ratio = delta_size / full_size

                if ratio >= size_ratio_threshold:
                    # Auto-promote to CHECKPOINT; discard the non-beneficial delta artifact.
                    console.print(
                        f"[yellow]⚠ Compressed delta is {ratio * 100:.1f}% of full checkpoint "
                        f"(threshold: {size_ratio_threshold * 100:.0f}%) — auto-promoting to CHECKPOINT.[/yellow]"
                    )
                    (delta_dir / delta_params_meta["file"]).unlink(missing_ok=True)
                    delta_params_meta = None
                    commit_type = "CHECKPOINT"
                    artifact_encoding = ARTIFACT_ENCODING_FULL
                    artifact_meta = full_compressed_meta
                else:
                    # Keep compressed delta only (discard temporary compressed full checkpoint).
                    (commit_dir / full_compressed_meta["file"]).unlink(missing_ok=True)
                    delta_params_meta["previousCommitHash"] = previous_commit_hash
                    artifact_encoding = ARTIFACT_ENCODING_DELTA
                    artifact_meta = delta_params_meta
                    console.print("[green]✓ Delta computed and compressed[/green]")
                    console.print(f"  File: {delta_params_meta['file']} ({delta_params_meta['codec']})")
                    console.print(
                        f"  Size: {delta_size / 1024:.2f} KB "
                        f"({ratio * 100:.1f}% of compressed checkpoint)"
                    )
                    console.print(f"  Hash: {delta_params_meta['hash'][:16]}...")

        if commit_type == "CHECKPOINT":
            params_info["compressed"] = full_compressed_meta
            commit_data["params"] = params_info
            commit_data["deltaParams"] = None
            artifact_encoding = ARTIFACT_ENCODING_FULL
            artifact_meta = full_compressed_meta
            console.print("[green]✓ Checkpoint compressed[/green]")
            console.print(f"  File: {full_compressed_meta['file']} ({full_compressed_meta['codec']})")
            console.print(
                f"  Size: {full_compressed_meta['compressedSize'] / 1024:.2f} KB "
                f"(raw: {full_compressed_meta['originalSize'] / 1024:.2f} KB)"
            )
        else:
            commit_data["deltaParams"] = delta_params_meta

        # Record ADR 0011 commit metadata.
        commit_data["architectureHash"] = current_architecture_hash
        commit_data["previousArchitectureHash"] = previous_architecture_hash
        commit_data["architectureChanged"] = architecture_changed
        commit_data["classSpaceHash"] = current_class_space_hash
        commit_data["previousClassSpaceHash"] = previous_class_space_hash
        commit_data["classSpaceChanged"] = class_space_changed
        commit_data["message"] = message
        commit_data["commitType"] = commit_type
        commit_data["previousCommitHash"] = previous_commit_hash

        commit_data["artifactEncoding"] = artifact_encoding
        commit_data["reconstructedParamHash"] = reconstructed_param_hash
        commit_data["codec"] = artifact_meta["codec"]
        commit_data["compressionMode"] = COMPRESSION_MODE_LOSSLESS
        commit_data["deltaEncoding"] = DELTA_ENCODING_DENSE
        commit_data["artifactFormatVersion"] = ARTIFACT_FORMAT_VERSION
        commit_data["parameterDtype"] = parameter_dtype

        staged_metrics = _load_staged_metrics(flair_dir)
        if staged_metrics is not None:
            commit_data["metrics"] = staged_metrics

        from .utils.chain_hash import stamp_commit_integrity

        try:
            commit_data, sig_warning = stamp_commit_integrity(
                commit_data,
                flair_dir,
                previous_commit_hash=previous_commit_hash,
            )
        except RuntimeError as exc:
            console.print(f"[red]✗ {exc}[/red]")
            raise typer.Exit(code=1)

        if sig_warning:
            console.print(f"[yellow]⚠ {sig_warning}[/yellow]")

        commit_file = commit_dir / "commit.json"
        with open(commit_file, "w", encoding="utf-8") as f:
            json.dump(commit_data, f, indent=2)

        # Advance local HEAD pointer to this finalized commit so offline commits chain cleanly.
        head_file = flair_dir / "HEAD"
        if head_file.exists():
            try:
                with open(head_file, "r", encoding="utf-8") as hf:
                    updated_head = json.load(hf)
                if isinstance(updated_head, dict):
                    updated_head["latestCommitHash"] = commit_hash
                    updated_head["previousCommit"] = commit_hash
                    with open(head_file, "w", encoding="utf-8") as hf:
                        json.dump(updated_head, hf, indent=2)
            except Exception:
                pass

        if commit_type == "DELTA":
            console.print("\n[dim]Cleaning up old full parameters...[/dim]")
            cleaned = _cleanup_old_full_params()
            if cleaned > 0:
                console.print(f"[dim]Cleaned {cleaned} commit(s)[/dim]")

        console.print("\n[green]✓ Commit finalized[/green]")
        console.print(f"  Commit hash: {commit_hash[:16]}...")
        console.print(f"  Commit type: {commit_type} (encoding: {artifact_encoding})")
        console.print(f"  Codec: {artifact_meta['codec']} (lossless, v{ARTIFACT_FORMAT_VERSION})")
        console.print(f"  Artifact hash (paramHash): {artifact_meta['hash'][:16]}...")
        console.print(f"  Reconstructed state hash: {reconstructed_param_hash[:16]}...")
        console.print(f"  Message: {message}")

        # Soft nudge when local commit directory reaches retention limit (ADR 0011).
        local_commits_dir = flair_dir / ".local_commits"
        if local_commits_dir.exists():
            total_local = sum(1 for p in local_commits_dir.iterdir() if p.is_dir())
            if total_local >= 25:
                console.print(
                    f"\n[dim]Tip: You have {total_local} local commits. "
                    "It would be safer to push to FlairHub — might save you a little local space ;)[/dim]"
                )

        _delete_staged_metrics(flair_dir)

        if previous_commit_hash == "_GENESIS_COMMIT_":
            repo_cfg = None
            repo_file = flair_dir / "repo.json"
            if repo_file.exists():
                try:
                    with open(repo_file, "r", encoding="utf-8") as rf:
                        repo_cfg = json.load(rf)
                except Exception:
                    repo_cfg = None
            if not get_staged_basemodel(flair_dir) and not is_basemodel_pushed_locally(repo_cfg, flair_dir):
                console.print(
                    "\n[yellow]⚠ Reminder: This is the first commit in the repository.[/yellow]\n"
                    "[yellow]  The first commit mandatorily requires a base model before pushing.[/yellow]\n"
                    "[yellow]  Stage one with: flair basemodel add <model_file>[/yellow]"
                )

        console.print("\n[dim]Next step:[/dim]")
        console.print("  Run 'flair push' to upload commit to repository")

    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]✗ Failed to finalize commit: {str(e)}[/red]")
        raise typer.Exit(code=1)
