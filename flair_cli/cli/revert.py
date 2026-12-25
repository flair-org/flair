"""
Revert command: Revert to the previous commit (HEAD - 1).
Creates a new checkpoint commit with the parent's parameters.
"""
from __future__ import annotations
import typer
from rich.console import Console
from pathlib import Path
import json
import shutil
from uuid import uuid4

from .utils.local_commits import _get_commit_by_hash, _get_flair_dir, _get_head_info
from .utils.param_io import _load_numpy_params as _shared_load_numpy_params
from .utils.param_io import _load_pytorch_params as _shared_load_pytorch_params
from .utils.param_io import _save_numpy_params as _shared_save_numpy_params
from .utils.param_io import _save_pytorch_params as _shared_save_pytorch_params
from .utils.reconstruction import _reconstruct_params_from_checkpoint as _shared_reconstruct_params_from_checkpoint
from .utils.architecture import compute_architecture_hash

app = typer.Typer()
console = Console()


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


def _reconstruct_params_from_checkpoint(target_commit_hash: str, framework: str) -> dict | None:
    """Reconstruct parameters by traversing back to checkpoint and applying deltas."""
    return _shared_reconstruct_params_from_checkpoint(
        target_commit_hash,
        framework,
        info=lambda msg: console.print(f"[dim]{msg}[/dim]") if not msg.startswith("✓") else console.print(f"[green]{msg}[/green]"),
        warn=lambda msg: console.print(f"[yellow]Warning: {msg}[/yellow]"),
    )


def _get_parent_full_params(parent_commit_hash: str, framework: str) -> dict | None:
    """Get or reconstruct parent commit's full parameters."""
    if parent_commit_hash == "_GENESIS_COMMIT_":
        return None
    
    # Try to get parent commit
    commit_result = _get_commit_by_hash(parent_commit_hash)
    if not commit_result:
        console.print(f"[yellow]Warning: Parent commit {parent_commit_hash[:16]}... not found[/yellow]")
        return None
    
    commit_data, commit_dir = commit_result
    
    # Check if full params exist
    params_info = commit_data.get("params")
    if params_info and params_info.get("file"):
        params_file = commit_dir / params_info["file"]
        if params_file.exists():
            console.print(f"[dim]Loading parent full params[/dim]")
            if framework == "pytorch":
                return _load_pytorch_params(params_file)
            else:
                return _load_numpy_params(params_file)
    
    # Full params missing, need to reconstruct
    console.print(f"[dim]Parent full params not found, reconstructing...[/dim]")
    return _reconstruct_params_from_checkpoint(parent_commit_hash, framework)


@app.command()
def revert(
    target: str = typer.Argument("HEAD", help="Commit to revert (currently only 'HEAD' is supported)"),
    message: str = typer.Option(None, "-m", "--message", help="Custom revert commit message")
):
    """Revert to the previous commit.
    
    In v1, only supports reverting the latest commit (HEAD).
    Cannot revert arbitrary commits in history, as earlier model updates depend on later ones.
    
    Creates a new local checkpoint commit with the parent's parameters.
    The new commit:
    - Has the same parameters as the parent (HEAD - 1)
    - Becomes the new HEAD
    - Is stored locally and ready to push
    - Records which commit was reverted in metadata
    
    The original commits are NOT modified or deleted.
    
    Examples:
      flair revert          # Revert latest commit
      flair revert HEAD     # Same as above
      flair revert -m "Undo training error"  # Custom message
    """
    try:
        console.print("\n[cyan]Reverting latest commit...[/cyan]\n")
        
        # Check if we're in a Flair repository
        flair_dir = _get_flair_dir()
        
        # Get current HEAD info
        head_info = _get_head_info()
        if not head_info:
            console.print("[red]✗ No commits found. Cannot revert from genesis.[/red]")
            raise typer.Exit(code=1)
        
        # Validate that target is HEAD (in v1 we only support reverting HEAD)
        if target != "HEAD":
            console.print(f"[red]✗ Revert of '{target}' not supported in v1.[/red]")
            console.print("[yellow]Currently only 'flair revert HEAD' is supported.[/yellow]")
            raise typer.Exit(code=1)
        
        # Get current HEAD commit hash
        current_head_hash = head_info.get("latestCommitHash") or head_info.get("previousCommit")
        if not current_head_hash:
            console.print("[red]✗ Could not determine current HEAD commit.[/red]")
            raise typer.Exit(code=1)
        
        # Validate that current HEAD is not genesis
        current_commit_result = _get_commit_by_hash(current_head_hash)
        if not current_commit_result:
            console.print(f"[red]✗ Current HEAD commit not found: {current_head_hash[:16]}...[/red]")
            raise typer.Exit(code=1)
        
        current_commit_data, current_commit_dir = current_commit_result
        
        # Get parent commit hash from current commit
        parent_commit_hash = current_commit_data.get("previousCommitHash")
        if not parent_commit_hash or parent_commit_hash == "_GENESIS_COMMIT_":
            console.print("[red]✗ Cannot revert genesis commit.[/red]")
            console.print("[yellow]Genesis commit has no parent to revert to.[/yellow]")
            raise typer.Exit(code=1)
        
        console.print(f"[dim]Current HEAD: {current_head_hash[:16]}...[/dim]")
        console.print(f"[dim]Parent commit: {parent_commit_hash[:16]}...[/dim]\n")
        
        # Get repo config for framework
        repo_file = flair_dir / "repo.json"
        if not repo_file.exists():
            console.print("[red]Repository info not found.[/red]")
            raise typer.Exit(code=1)
        
        with open(repo_file, 'r') as f:
            repo_config = json.load(f)
        
        framework = repo_config.get("metadata", {}).get("framework") or repo_config.get("framework", "pytorch")
        framework = framework.lower()
        
        # Reconstruct or load parent's full parameters
        console.print("[cyan]Step 1/4: Loading parent parameters...[/cyan]")
        parent_params = _get_parent_full_params(parent_commit_hash, framework)
        if parent_params is None:
            console.print("[red]✗ Failed to load or reconstruct parent parameters[/red]")
            raise typer.Exit(code=1)
        
        console.print(f"[green]✓ Parent parameters loaded ({len(parent_params)} parameter(s))[/green]\n")
        
        # Create new commit directory
        console.print("[cyan]Step 2/4: Creating revert commit...[/cyan]")
        local_commits_dir = flair_dir / ".local_commits"
        local_commits_dir.mkdir(exist_ok=True)
        
        # Generate new commit hash
        revert_commit_hash = str(uuid4())
        revert_commit_dir = local_commits_dir / revert_commit_hash
        revert_commit_dir.mkdir(exist_ok=True)
        
        # Save parent's parameters as the revert commit's full params
        if framework == "pytorch":
            params_filename = "params.pt"
        else:
            params_filename = "params.npz"
        
        params_file = revert_commit_dir / params_filename
        
        if framework == "pytorch":
            success = _save_pytorch_params(parent_params, params_file)
        else:
            success = _save_numpy_params(parent_params, params_file)
        
        if not success:
            console.print("[red]✗ Failed to save parameters[/red]")
            raise typer.Exit(code=1)

        current_architecture_hash = compute_architecture_hash(parent_params, framework=framework)
        
        size_mb = params_file.stat().st_size / (1024 * 1024)
        console.print(f"[green]✓ Revert commit directory created[/green]")
        console.print(f"  Path: {revert_commit_dir}")
        console.print(f"  Params saved: {params_filename} ({size_mb:.2f} MB)\n")
        
        # Load parent commit metadata
        parent_commit_result = _get_commit_by_hash(parent_commit_hash)
        if not parent_commit_result:
            console.print("[red]✗ Parent commit not found[/red]")
            raise typer.Exit(code=1)
        
        parent_commit_data, _ = parent_commit_result
        
        # Create commit.json for revert commit
        console.print("[cyan]Step 3/3: Finalizing revert commit...[/cyan]")
        
        # Determine default message
        if not message:
            message = f"Revert {current_head_hash[:16]}"
        
        from .utils.artifact_codec import (
            ARTIFACT_ENCODING_FULL,
            ARTIFACT_FORMAT_VERSION,
            COMPRESSION_MODE_LOSSLESS,
            DELTA_ENCODING_DENSE,
            compress_artifact_file,
            compute_file_sha256,
        )
        from .utils.canonical_tensor_hash import compute_reconstructed_param_hash, infer_parameter_dtype

        parameter_dtype = infer_parameter_dtype(parent_params)
        reconstructed_param_hash = compute_reconstructed_param_hash(parent_params)
        compressed_meta = compress_artifact_file(
            params_file,
            revert_commit_dir,
            artifact_encoding=ARTIFACT_ENCODING_FULL,
            parameter_dtype=parameter_dtype,
        )

        revert_commit_data = {
            "commitHash": revert_commit_hash,
            "architecture": framework,
            "architectureHash": current_architecture_hash,
            "previousArchitectureHash": parent_commit_data.get("architectureHash"),
            "architectureChanged": parent_commit_data.get("architectureHash") not in (None, current_architecture_hash),
            "params": {
                "file": params_filename,
                "hash": compute_file_sha256(params_file),
                "compressed": compressed_meta,
            },
            "deltaParams": None,  # Revert commits are always checkpoints, no delta
            "message": message,
            "commitType": "CHECKPOINT",
            "artifactEncoding": ARTIFACT_ENCODING_FULL,
            "reconstructedParamHash": reconstructed_param_hash,
            "codec": compressed_meta["codec"],
            "compressionMode": COMPRESSION_MODE_LOSSLESS,
            "deltaEncoding": DELTA_ENCODING_DENSE,
            "artifactFormatVersion": ARTIFACT_FORMAT_VERSION,
            "parameterDtype": parameter_dtype,
            "createdAt": None,
            "previousCommitHash": current_head_hash,
            "metadata": {
                "reverts": current_head_hash
            }
        }
        
        from .utils.chain_hash import stamp_commit_integrity

        try:
            revert_commit_data, sig_warning = stamp_commit_integrity(
                revert_commit_data,
                flair_dir,
                previous_commit_hash=current_head_hash,
            )
        except RuntimeError as exc:
            console.print(f"[red]✗ {exc}[/red]")
            raise typer.Exit(code=1)

        if sig_warning:
            console.print(f"[yellow]⚠ {sig_warning}[/yellow]")

        commit_file = revert_commit_dir / "commit.json"
        with open(commit_file, 'w') as f:
            json.dump(revert_commit_data, f, indent=2)
        
        console.print(f"[green]✓ Commit finalized[/green]\n")
        
        # Update HEAD to point to new revert commit
        new_head_data = {
            "currentBranch": head_info.get("currentBranch", "main"),
            "branchHash": head_info.get("branchHash"),
            "latestCommitHash": revert_commit_hash,
            "previousCommit": revert_commit_hash
        }
        
        head_file = flair_dir / "HEAD"
        with open(head_file, 'w') as f:
            json.dump(new_head_data, f, indent=2)
        
        console.print("[bold green]═══════════════════════════════════[/bold green]")
        console.print(f"[bold green]✓ Revert successful![/bold green]")
        console.print(f"[bold green]═══════════════════════════════════[/bold green]\n")
        console.print(f"[green]Reverted latest commit {current_head_hash[:16]}...[/green]")
        console.print(f"[green]Created compensating checkpoint commit {revert_commit_hash[:16]}...[/green]\n")
        
        console.print("[cyan]Summary:[/cyan]")
        console.print(f"  [dim]Reverted commit: {current_head_hash[:16]}...[/dim]")
        console.print(f"  [dim]New HEAD: {revert_commit_hash[:16]}...[/dim]")
        console.print(f"  [dim]Commit type: CHECKPOINT[/dim]")
        console.print(f"  [dim]Message: {message}[/dim]")
        console.print(f"  [dim]Metadata: {{'reverts': '{current_head_hash[:16]}...'}}[/dim]\n")
        
        console.print("[dim]Next steps:[/dim]")
        console.print("  Run 'flair push' to upload the revert commit to remote")
        
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]✗ Revert failed: {str(e)}[/red]")
        raise typer.Exit(code=1)
