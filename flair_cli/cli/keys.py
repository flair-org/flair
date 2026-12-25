"""Keys command group: manage local public-key trust & revocation (.flair/keys/).

Reuses existing Ed25519 SSH Auth Keys (ssh-agent / ~/.ssh/id_ed25519_flair).
Never creates or stores private keys inside the repository.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from .utils.commit_signing import load_ssh_agent_identities
from .utils.key_store import (
    load_trust_store,
    revoke_key,
    trust_public_key,
)
from .utils.local_commits import _get_flair_dir

app = typer.Typer(help="Manage trusted public keys and revocations (.flair/keys/)")
console = Console()


@app.command("list")
def list_keys() -> None:
    """List trusted and revoked Ed25519 public keys in .flair/keys/trust.json."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    store = load_trust_store(flair_dir)
    keys = store.get("keys") or {}
    if not keys:
        console.print("[dim]No trusted keys registered in .flair/keys/trust.json.[/dim]")
        console.print("[dim]Use 'flair keys trust <pub-key-file>' to add one.[/dim]")
        raise typer.Exit(code=0)

    table = Table(title="Trusted Repository Keys")
    table.add_column("Fingerprint", style="cyan")
    table.add_column("Label")
    table.add_column("Status")
    table.add_column("Trusted At", style="dim")

    for fp, entry in sorted(keys.items()):
        if entry.get("compromised"):
            status = f"[red]COMPROMISED[/red] ({entry.get('revokedAt') or '?'})"
        elif entry.get("revokedAt"):
            status = f"[yellow]REVOKED[/yellow] ({entry['revokedAt']})"
        else:
            status = "[green]TRUSTED[/green]"
        table.add_row(fp, entry.get("label") or "-", status, entry.get("trustedAt") or "-")

    console.print(table)


@app.command("export")
def export_key(
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Optional output file for the public key"),
    key_id: Optional[str] = typer.Option(None, "--key-id", help="Optional fingerprint prefix when multiple keys are loaded"),
) -> None:
    """Export the local Ed25519 SSH Auth Key public key (never the private key)."""
    identities = load_ssh_agent_identities()
    if not identities:
        console.print("[red]No Ed25519 SSH Auth Key found in ssh-agent or ~/.ssh/id_ed25519_flair.[/red]")
        console.print("[yellow]Fix: Run 'flair auth ssh setup' or load your key into ssh-agent.[/yellow]")
        raise typer.Exit(code=1)

    selected = identities[0]
    if key_id:
        needle = key_id.strip()
        matches = [i for i in identities if needle in i.fingerprint]
        if not matches:
            console.print(f"[red]No loaded SSH Auth Key matches '{key_id}'.[/red]")
            raise typer.Exit(code=1)
        if len(matches) > 1:
            console.print(f"[red]Key selector '{key_id}' is ambiguous across loaded keys.[/red]")
            raise typer.Exit(code=1)
        selected = matches[0]

    pub_line = f"{selected.public_key_openssh}\n"
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(pub_line, encoding="utf-8")
        console.print(f"[green]✓ Exported public key[/green] {selected.fingerprint} -> {out}")
    else:
        typer.echo(selected.public_key_openssh)


@app.command("trust")
def trust_key(
    file: Path = typer.Argument(..., help="Path to an OpenSSH Ed25519 public key file (.pub)"),
    label: Optional[str] = typer.Option(None, "--label", "-l", help="Optional human-readable label"),
) -> None:
    """Add an OpenSSH Ed25519 public key to .flair/keys/trust.json."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    if not file.exists():
        console.print(f"[red]Public key file not found: {file}[/red]")
        raise typer.Exit(code=1)

    try:
        content = file.read_text(encoding="utf-8")
        entry = trust_public_key(flair_dir, content, label=label)
    except ValueError as exc:
        console.print(f"[red]✗ Failed to trust key: {exc}[/red]")
        raise typer.Exit(code=1)

    try:
        from .utils.audit_log import append_audit_event

        append_audit_event(
            flair_dir,
            "key.trust",
            actor=label,
            details={"fingerprint": entry["fingerprint"]},
        )
    except Exception:
        pass

    console.print(f"[green]✓ Trusted key[/green] {entry['fingerprint']}")
    if entry.get("label"):
        console.print(f"  Label: {entry['label']}")


@app.command("revoke")
def revoke_trusted_key(
    key_id: str = typer.Argument(..., help="Key fingerprint or unique prefix to revoke"),
    reason: Optional[str] = typer.Option(None, "--reason", "-m", help="Reason for revocation"),
    compromised: bool = typer.Option(
        False,
        "--compromised",
        help="Flag ALL signatures from this key (including historical ones) as invalid.",
    ),
) -> None:
    """Revoke a trusted key in .flair/keys/trust.json.

    Without --compromised, signatures made before revokedAt remain valid.
    With --compromised, every signature from this key is flagged as invalid.
    """
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    try:
        entry = revoke_key(flair_dir, key_id, reason=reason, compromised=compromised)
    except ValueError as exc:
        console.print(f"[red]✗ Failed to revoke key: {exc}[/red]")
        raise typer.Exit(code=1)

    try:
        from .utils.audit_log import append_audit_event

        append_audit_event(
            flair_dir,
            "key.revoke",
            details={
                "fingerprint": entry["fingerprint"],
                "revokedAt": entry["revokedAt"],
                "compromised": bool(entry.get("compromised")),
                "reason": entry.get("revocationReason"),
            },
        )
    except Exception:
        pass

    mode = "COMPROMISED (all signatures flagged)" if entry.get("compromised") else f"revoked at {entry['revokedAt']}"
    console.print(f"[yellow]✓ Key revoked:[/yellow] {entry['fingerprint']} — {mode}")
    if entry.get("revocationReason"):
        console.print(f"  Reason: {entry['revocationReason']}")
