"""Tag command: named, protectable release markers stored in .flair/tags.json (ADR 0014)."""
from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from ..core import session
from .audit_cmd import _resolve_ref_including_tags
from .utils.governance_store import create_tag, delete_tag, load_tags
from .utils.local_commits import _get_flair_dir

console = Console()


def _current_actor() -> str:
    sess = session.load_session()
    if sess and (sess.principal or sess.wallet_address):
        return str(sess.principal or sess.wallet_address)
    return "local"


def tag(
    name: Optional[str] = typer.Argument(None, help="Tag name to create"),
    ref: Optional[str] = typer.Argument(None, help="Target commit/branch (default: HEAD)"),
    message: Optional[str] = typer.Option(None, "-m", "--message", help="Optional tag message"),
    sign: bool = typer.Option(False, "--sign", help="Sign the tag with your Ed25519 SSH Auth Key"),
    force: bool = typer.Option(False, "--force", "-f", help="Move an existing tag"),
    list_tags: bool = typer.Option(False, "--list", "-l", help="List all tags"),
    delete_name: Optional[str] = typer.Option(None, "-d", "--delete", help="Delete specified tag"),
) -> None:
    """Create, list, move, or delete named release tags bound to chainHash."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    actor = _current_actor()

    if delete_name:
        try:
            delete_tag(flair_dir, delete_name, actor=actor)
        except (FileNotFoundError, PermissionError) as exc:
            console.print(f"[red]✗ {exc}[/red]")
            raise typer.Exit(code=1)
        console.print(f"[green]✓ Deleted tag '{delete_name}'[/green]")
        return

    if list_tags or not name:
        tags = load_tags(flair_dir)
        if not tags:
            console.print("[dim]No tags found.[/dim]")
            return
        table = Table(title="Repository Tags")
        table.add_column("Tag", style="cyan", no_wrap=True)
        table.add_column("Commit", no_wrap=True)
        table.add_column("Signed", no_wrap=True)
        table.add_column("Message")
        for tname, tdata in sorted(tags.items()):
            table.add_row(
                tname,
                str(tdata.get("commitHash") or "")[:12],
                "yes" if tdata.get("signature") else "no",
                str(tdata.get("message") or "-"),
            )
        Console(width=max(console.width, 120)).print(table)
        return

    target = _resolve_ref_including_tags(ref or "HEAD", flair_dir)
    if target is None:
        console.print(f"[red]Ref '{ref or 'HEAD'}' not found.[/red]")
        raise typer.Exit(code=1)

    try:
        entry = create_tag(
            flair_dir,
            name,
            target[0],
            message=message,
            sign=sign,
            force=force,
            actor=actor,
        )
    except (FileExistsError, PermissionError, RuntimeError, ValueError) as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)

    signed_label = f" (signed by {entry['signature']['keyFingerprint']})" if entry.get("signature") else ""
    console.print(f"[green]✓ Tag '{name}'[/green] -> {str(entry['commitHash'])[:12]}{signed_label}")
