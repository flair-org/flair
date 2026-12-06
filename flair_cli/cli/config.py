"""
Configuration commands to manage ~/.flair/config.yaml
"""
from __future__ import annotations
import typer
from rich.console import Console
from rich.table import Table

from ..core import config as config_mod
import os

app = typer.Typer()
console = Console()


@app.command("view")
def view():
    """View current configuration (including defaults).
    
    Shows active values resolved from:
    1. Environment variables (FLAIR_*)
    2. ~/.flair/config.yaml
    3. Built-in defaults
    """
    cfg = config_mod.load_config()
    table = Table(title="Flair Configuration")
    table.add_column("Key", style="cyan")
    table.add_column("Value", style="green")
    table.add_column("Source", style="dim")
    
    api_base = os.environ.get("FLAIR_API_BASE") or cfg.api_base_url or "http://localhost:2112"
    api_source = "env" if os.environ.get("FLAIR_API_BASE") else ("config" if config_mod.CONFIG_PATH.exists() else "default")
    table.add_row("api_base_url", api_base, f"[dim]({api_source})[/dim]")
    
    auth = os.environ.get("FLAIR_AUTH_URL") or cfg.auth_url or "http://localhost:3000"
    auth_source = "env" if os.environ.get("FLAIR_AUTH_URL") else ("config" if config_mod.CONFIG_PATH.exists() else "default")
    table.add_row("auth_url", auth, f"[dim]({auth_source})[/dim]")
    
    timeout_minutes = config_mod.get_fallback_session_timeout_minutes(cfg)
    table.add_row(
        "session_timeout_minutes",
        f"{timeout_minutes} (fallback)",
        "config",
    )
    cli_ssh_timeout_minutes = config_mod.get_fallback_cli_ssh_session_timeout_minutes(cfg)
    cli_ssh_timeout_source = "env" if os.environ.get("CLI_SSH_JWT_EXPIRES_IN_SECONDS") else "config"
    table.add_row(
        "cli_ssh_timeout_min",
        f"{cli_ssh_timeout_minutes} (CLI SSH)",
        f"[dim]({cli_ssh_timeout_source})[/dim]",
    )
    hours_display = (
        cfg.session_timeout_hours
        if cfg.session_timeout_hours is not None
        else round(timeout_minutes / 60, 2)
    )
    table.add_row(
        "session_timeout_hours",
        f"{hours_display} (legacy alias)",
        "config",
    )
    resolved_key_path = str(config_mod.resolve_ssh_key_path(cfg=cfg))
    key_source = (
        "env"
        if os.environ.get("FLAIR_SSH_KEY_PATH")
        else ("config" if cfg.ssh_key_path else "default")
    )
    table.add_row("ssh_key_path", resolved_key_path, f"[dim]({key_source})[/dim]")
    
    console.print(table)
    console.print(f"\n[dim]Config file: {config_mod.CONFIG_PATH}[/dim]")


@app.command("reset")
def reset():
    """Reset config.yaml to Flair's built-in defaults without clearing the session."""
    default_cfg = config_mod.FlairConfig()
    config_mod.save_config(default_cfg)
    console.print(f"[green]Configuration reset to defaults.[/green]")
    console.print(f"[dim]Config saved to {config_mod.CONFIG_PATH}[/dim]")
    console.print("[dim]Authentication session and repository data were preserved.[/dim]")


@app.command("set")
def set_config(
    api_base_url: str = typer.Option(None, help="Backend API base URL"),
    auth_url: str = typer.Option(None, help="Auth frontend URL"),
    session_timeout_minutes: int = typer.Option(
        None,
        help="Fallback session timeout in minutes for opaque/non-JWT tokens (default: 30)",
    ),
    cli_ssh_session_timeout_minutes: int = typer.Option(
        None,
        help="CLI SSH Session Token fallback timeout in minutes (default: 15, matching backend 900s)",
    ),
    session_timeout_hours: float = typer.Option(
        None,
        help="Legacy alias: fallback session timeout in hours for opaque/non-JWT tokens",
    ),
    ssh_key_path: str = typer.Option(
        None,
        help="Path to the Flair SSH Auth Key private file (default: ~/.ssh/id_ed25519_flair)",
    ),
):
    """Set configuration values in ~/.flair/config.yaml.
    
    For production deployments, you can set these values in the config file
    or via environment variables:
    
      export FLAIR_API_BASE=https://api.example.com
      export FLAIR_AUTH_URL=https://auth.example.com
    
    Example:
      flair config set --auth-url https://auth.myorg.com --session-timeout-minutes 30
    """
    cfg = config_mod.load_config()
    changed = False
    
    if api_base_url:
        cfg.api_base_url = api_base_url
        console.print(f"✓ Set api_base_url = {api_base_url}", style="green")
        changed = True
    
    if auth_url:
        cfg.auth_url = auth_url
        console.print(f"✓ Set auth_url = {auth_url}", style="green")
        changed = True
    
    if session_timeout_minutes is not None:
        if session_timeout_minutes <= 0:
            console.print("[red]session_timeout_minutes must be a positive integer.[/red]")
            raise typer.Exit(code=1)
        cfg.session_timeout_minutes = session_timeout_minutes
        cfg.session_timeout_hours = None
        console.print(f"✓ Set session_timeout_minutes = {session_timeout_minutes}", style="green")
        changed = True
    
    if session_timeout_hours is not None:
        if session_timeout_hours <= 0:
            console.print("[red]session_timeout_hours must be greater than 0.[/red]")
            raise typer.Exit(code=1)
        cfg.session_timeout_hours = session_timeout_hours
        cfg.session_timeout_minutes = max(1, int(round(session_timeout_hours * 60)))
        console.print(f"✓ Set session_timeout_hours = {session_timeout_hours}", style="green")
        changed = True
    
    if cli_ssh_session_timeout_minutes is not None:
        if cli_ssh_session_timeout_minutes <= 0:
            console.print("[red]cli_ssh_session_timeout_minutes must be a positive integer.[/red]")
            raise typer.Exit(code=1)
        cfg.cli_ssh_session_timeout_minutes = cli_ssh_session_timeout_minutes
        console.print(
            f"✓ Set cli_ssh_session_timeout_minutes = {cli_ssh_session_timeout_minutes}",
            style="green",
        )
        changed = True

    if ssh_key_path:
        cfg.ssh_key_path = ssh_key_path
        console.print(f"✓ Set ssh_key_path = {ssh_key_path}", style="green")
        changed = True

    if changed:
        config_mod.save_config(cfg)
        console.print(f"[dim]Config saved to {config_mod.CONFIG_PATH}[/dim]")
    else:
        console.print("[yellow]No values to set[/yellow]")
