"""
Base model management commands.
Upload, check, and manage base models for repositories.
"""

from __future__ import annotations
import typer
from rich.console import Console
from pathlib import Path
import json
import httpx

from ..api import client as api_client
from ..core.config import ALLOWED_BASE_MODEL_EXTENSIONS
from ..core.session import load_session
from .utils.basemodel_staging import (
    get_basemodel_meta_path,
    get_staged_basemodel,
    load_basemodel_state,
    stage_basemodel_file,
    unstage_basemodel,
)
from .utils.errors import handle_cli_exception

app = typer.Typer()
console = Console()

# function to get the current repository info thats stored in .flair/repo.json
def _get_current_repo() -> dict | None:
    """Get current repository info from .flair/repo.json"""
    flair_dir = Path.cwd() / ".flair"
    repo_file = flair_dir / "repo.json"
    if not repo_file.exists():
        return None
    try:
        with open(repo_file, "r") as f:
            return json.load(f)
    except Exception:
        return None


def _check_base_model_exists(repo_hash: str) -> tuple[bool, str | None]:
    """Check if base model already exists for repo.
    
    Returns:
        (exists: bool, url: str | None)
    """
    try:
        result = api_client.get_base_model_url(repo_hash)
        return True, result.get("data")
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400:
            # No base model exists
            return False, None
        raise


def _check_user_authorization(repo_hash: str) -> bool:
    """Check if current user is owner or admin of the repository.

    Supports any canonical identity attached to the active Auth Session
    (Google principal, Solana wallet address, or linked identities from SSH auth).

    Returns:
        True if user is authorized (owner or admin), False otherwise
    """
    try:
        session = load_session()
        if not session:
            return False

        user_identities = {
            ident
            for ident in (session.principal, session.wallet_address)
            if isinstance(ident, str) and ident.strip()
        }
        if not user_identities:
            return False

        # Get repository details
        repo = api_client.get_repo_by_hash(repo_hash)

        # Check if user is owner
        owner_address = repo.get("ownerAddress")
        if owner_address and owner_address in user_identities:
            return True

        # Check if user is admin
        admin_ids = set(repo.get("adminIds") or [])
        if user_identities.intersection(admin_ids):
            return True

        return False
    except Exception:
        return False


def download_base_model(repo_hash: str, target_dir: Path, verbose: bool = True) -> bool:
    """Download base model from repository.
    
    Args:
        repo_hash: Repository hash
        target_dir: Directory to save the base model
        verbose: Print download progress
        
    Returns:
        True if successful, False otherwise
    """
    try:
        # Get base model URL and extension
        result = api_client.get_base_model_url(repo_hash)
        url = result.get("data")
        file_extension = result.get("fileExtension")
        
        if not url or not file_extension:
            if verbose:
                console.print("[yellow]No base model available for this repository[/yellow]")
            return False
        
        # Determine filename
        filename = f"base_model{file_extension}"
        target_path = target_dir / filename
        
        if verbose:
            console.print(f"[dim]Downloading base model ({file_extension})...[/dim]")
        
        # Download the file
        import httpx
        with httpx.stream("GET", url, timeout=120) as response:
            response.raise_for_status()
            with open(target_path, "wb") as f:
                for chunk in response.iter_bytes(chunk_size=8192):
                    f.write(chunk)
        
        if verbose:
            size_mb = target_path.stat().st_size / (1024 * 1024)
            console.print(f"✓ Base model downloaded: {filename} ({size_mb:.2f} MB)", style="green")
        
        return True
        
    except httpx.HTTPStatusError as e:
        if e.response.status_code == 400:
            # No base model exists
            if verbose:
                console.print("[dim]No base model available[/dim]")
            return False
        if verbose:
            console.print(f"[red]Failed to download base model: {e}[/red]")
        return False
    except Exception as e:
        if verbose:
            console.print(f"[red]Failed to download base model: {e}[/red]")
        return False


def upload_base_model(repo_hash: str, file_path: Path, force: bool = False) -> bool:
    """Upload a base model file to repository.
    
    Args:
        repo_hash: Repository hash
        file_path: Path to base model file
        force: Skip confirmation prompts
        
    Returns:
        True if successful, False otherwise
    """
    # Validate file extension
    if file_path.suffix.lower() not in ALLOWED_BASE_MODEL_EXTENSIONS:
        console.print(f"[red]Invalid file type: {file_path.suffix}[/red]")
        console.print(f"[dim]Allowed types: {', '.join(ALLOWED_BASE_MODEL_EXTENSIONS)}[/dim]")
        return False
    
    # Check if file exists
    if not file_path.exists():
        console.print(f"[red]File not found: {file_path}[/red]")
        return False
    
    # Check if base model already exists
    exists, existing_url = _check_base_model_exists(repo_hash)
    
    if exists:
        console.print("[red]Base model already exists. Base models are immutable and cannot be overwritten.[/red]")
        return False
    
    # Upload the file
    try:
        console.print(f"[dim]Uploading {file_path.name} ({file_path.stat().st_size / 1024:.2f} KB)...[/dim]")
        result = api_client.upload_base_model(repo_hash, file_path)
        
        cid = result.get("cid")
        url = result.get("url")
        
        console.print("✓ Base model uploaded successfully!", style="green")
        console.print(f"  CID: {cid}")
        console.print(f"  URL: {url}")
        return True
        
    except typer.Exit:
        raise
    except Exception as e:
        handle_cli_exception(e, context="Base model upload", endpoint="/repo/hash/basemodel/upload")
        return False


@app.command()
def add(
    filename: str = typer.Argument(..., help="Base model file to stage locally for the first push"),
    force: bool = typer.Option(False, "--force", "-f", help="Replace an already-staged unpushed base model")
):
    """Stage a base model file locally for atomic upload during the repository's first push.

    Runs 100% offline. Only a repository owner or admin may upload a base model, and
    only with the repository's first (genesis) commit.

    Example:
      flair basemodel add model.pt
      flair basemodel add architecture.onnx --force
    """
    repo = _get_current_repo()
    if not repo:
        console.print("[red]Not in a Flair repository. Run 'flair init' first.[/red]")
        raise typer.Exit(code=1)

    current_session = load_session()
    principal = None
    if current_session:
        principal = current_session.principal or current_session.wallet_address

    file_path = Path(filename)
    if not file_path.is_absolute():
        file_path = Path.cwd() / filename

    success, message, exit_code, meta = stage_basemodel_file(
        file_path=file_path,
        force=force,
        repo_config=repo,
        principal=principal,
    )
    if not success:
        console.print(f"[red]{message}[/red]")
        raise typer.Exit(code=exit_code)

    console.print("✓ Base model staged locally for first push!", style="green")
    if meta:
        console.print(f"  File: {meta['fileName']} ({meta['size'] / 1024:.2f} KB)")
        console.print(f"  SHA-256: {meta['sha256'][:16]}...")
        console.print("  Status: STAGED (will be uploaded atomically on 'flair push')")


app.command(name="upload", help="Alias for 'flair basemodel add'")(add)


@app.command()
def check():
    """Check local staged and remote base model status for the current repository."""
    repo = _get_current_repo()
    if not repo:
        console.print("[red]Not in a Flair repository[/red]")
        raise typer.Exit(code=1)

    staged = get_staged_basemodel()
    if staged:
        meta, _ = staged
        console.print("[green]✓ Base model staged locally (pending first push)[/green]")
        console.print(f"  File: {meta.get('fileName')} ({meta.get('size', 0) / 1024:.2f} KB)")
        console.print(f"  SHA-256: {str(meta.get('sha256', ''))[:16]}...")
        return

    local_state = load_basemodel_state()
    if local_state and local_state.get("status") == "PUSHED":
        console.print("[green]✓ Base model exists (PUSHED)[/green]")
        if local_state.get("cid"):
            console.print(f"  CID: {local_state.get('cid')}")
        if local_state.get("url"):
            console.print(f"  URL: {local_state.get('url')}")
        return

    repo_hash = repo.get("hash") or repo.get("repoHash")
    if not repo_hash:
        console.print("[dim]No base model staged or uploaded[/dim]")
        return

    try:
        exists, url = _check_base_model_exists(repo_hash)
    except Exception:
        exists, url = False, None

    if exists:
        console.print("[green]✓ Base model exists[/green]")
        console.print(f"  URL: {url}")
    else:
        console.print("[dim]No base model staged or uploaded[/dim]")


@app.command()
def download(
    target_dir: str = typer.Option(".", "--target-dir", "-C", help="Directory to save base model")
):
    """Download base model from current repository.
    
    Example:
      flair basemodel download
      flair basemodel download --target-dir ./models
    """
    repo = _get_current_repo()
    if not repo:
        console.print("[red]Not in a Flair repository[/red]")
        raise typer.Exit(code=1)
    
    repo_hash = repo.get("hash") or repo.get("repoHash")
    
    # Resolve target directory
    target_path = Path(target_dir)
    if not target_path.is_absolute():
        target_path = Path.cwd() / target_dir
    
    # Create directory if it doesn't exist
    target_path.mkdir(parents=True, exist_ok=True)
    
    success = download_base_model(repo_hash, target_path, verbose=True)
    if not success:
        raise typer.Exit(code=1)


@app.command()
def delete(
    confirm: bool = typer.Option(False, "--yes", "-y", help="Skip confirmation prompt")
):
    """Unstage a local unpushed base model, or delete an uploaded remote base model (admin)."""
    repo = _get_current_repo()
    if not repo:
        console.print("[red]Not in a Flair repository[/red]")
        raise typer.Exit(code=1)

    # If a base model is only locally staged (unpushed), unstage it offline
    local_state = load_basemodel_state()
    if local_state and local_state.get("status") == "STAGED":
        if not confirm:
            proceed = typer.confirm("Are you sure you want to unstage the local base model?", default=False)
            if not proceed:
                console.print("[dim]Deletion cancelled[/dim]")
                return
        removed, msg = unstage_basemodel()
        if removed:
            console.print(f"✓ {msg}", style="green")
        else:
            console.print(f"[yellow]{msg}[/yellow]")
        return

    repo_hash = repo.get("hash") or repo.get("repoHash")
    if not repo_hash:
        console.print("[red]Could not determine repository hash[/red]")
        raise typer.Exit(code=1)

    if not _check_user_authorization(repo_hash):
        console.print("[red]Permission denied: only repository owner or admin can delete a base model.[/red]")
        raise typer.Exit(code=2)

    # Check if model exists remotely
    exists, _ = _check_base_model_exists(repo_hash)
    if not exists:
        console.print("[yellow]No base model to delete[/yellow]")
        return
    
    if not confirm:
        proceed = typer.confirm("Are you sure you want to delete the base model?", default=False)
        if not proceed:
            console.print("[dim]Deletion cancelled[/dim]")
            return
    
    try:
        api_client.delete_base_model(repo_hash)
        meta_path = get_basemodel_meta_path()
        if meta_path.exists():
            meta_path.unlink()
        console.print("✓ Base model deleted", style="green")
    except typer.Exit:
        raise
    except Exception as e:
        handle_cli_exception(e, context="Base model deletion", endpoint="/repo/hash/basemodel/delete")
