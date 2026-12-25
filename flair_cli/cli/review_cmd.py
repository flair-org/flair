"""Review command group: request, approve, reject, and list signed Review Records (ADR 0014)."""
from __future__ import annotations

from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from ..core import session
from .audit_cmd import _resolve_ref_including_tags
from .utils.governance_store import (
    create_review_decision,
    create_review_request,
    load_all_review_records,
    resolve_local_role,
)
from .utils.local_commits import _get_flair_dir

app = typer.Typer(help="Request, approve, reject, and list signed reviews")
console = Console()


def _current_actor() -> str:
    sess = session.load_session()
    if sess and (sess.principal or sess.wallet_address):
        return str(sess.principal or sess.wallet_address)
    return "local"


@app.command("request")
def request_review(
    ref: str = typer.Argument(..., help="Commit, tag, branch, or HEAD"),
    message: Optional[str] = typer.Option(None, "-m", "--message", help="Optional review request note"),
) -> None:
    """Request a review from repository owners/Admins."""
    try:
        flair_dir = _get_flair_dir()
        target = _resolve_ref_including_tags(ref, flair_dir)
    except Exception as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)
    if target is None:
        console.print(f"[red]Ref '{ref}' not found.[/red]")
        raise typer.Exit(code=1)

    rec = create_review_request(flair_dir, target[0], requester=_current_actor(), message=message)
    console.print(f"[green]✓ Review requested[/green] ({rec['reviewId']}) for {str(target[0]['commitHash'])[:12]}")


@app.command("approve")
def approve_review(
    ref: str = typer.Argument(..., help="Commit, tag, branch, or HEAD"),
    message: str = typer.Option(..., "-m", "--message", help="Approval reason"),
    eval_id: Optional[str] = typer.Option(None, "--eval", help="Optional Evaluation Record ID supporting approval"),
) -> None:
    """Approve a commit or branch (requires existing owner/Admin role)."""
    _record_decision(ref, "APPROVED", message, eval_id)


@app.command("reject")
def reject_review(
    ref: str = typer.Argument(..., help="Commit, tag, branch, or HEAD"),
    message: str = typer.Option(..., "-m", "--message", help="Rejection reason"),
    eval_id: Optional[str] = typer.Option(None, "--eval", help="Optional Evaluation Record ID supporting rejection"),
) -> None:
    """Reject a commit or branch (requires existing owner/Admin role)."""
    _record_decision(ref, "REJECTED", message, eval_id)


def _record_decision(ref: str, decision: str, message: str, eval_id: Optional[str]) -> None:
    try:
        flair_dir = _get_flair_dir()
        target = _resolve_ref_including_tags(ref, flair_dir)
    except Exception as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)
    if target is None:
        console.print(f"[red]Ref '{ref}' not found.[/red]")
        raise typer.Exit(code=1)

    actor = _current_actor()
    role = resolve_local_role(flair_dir, actor)
    try:
        rec = create_review_decision(
            flair_dir,
            target[0],
            decision=decision,
            message=message,
            reviewer=actor,
            role=role,
            eval_result_id=eval_id,
        )
    except (PermissionError, ValueError) as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)

    color = "green" if decision == "APPROVED" else "red"
    sig_info = rec["signature"]["keyFingerprint"] if isinstance(rec.get("signature"), dict) else "unsigned"
    console.print(f"[{color}]✓ Review {decision}[/{color}] ({rec['reviewId']}) — role: {rec['role']} — {sig_info}")


@app.command("list")
def list_reviews(
    ref: Optional[str] = typer.Option(None, "--commit", help="Optional filter by commit/tag/branch"),
) -> None:
    """List pending and completed Review Records."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    records = load_all_review_records(flair_dir)
    if ref:
        target = _resolve_ref_including_tags(ref, flair_dir)
        if target is None:
            console.print(f"[yellow]Ref '{ref}' not found.[/yellow]")
            raise typer.Exit(code=1)
        records = [r for r in records if r.get("chainHash") == target[0].get("chainHash")]

    if not records:
        console.print("[dim]No review records found.[/dim]")
        raise typer.Exit(code=0)

    table = Table(title="Review Records")
    table.add_column("Review ID", style="cyan", no_wrap=True)
    table.add_column("Decision", no_wrap=True)
    table.add_column("Commit", no_wrap=True)
    table.add_column("Role", no_wrap=True)
    table.add_column("Message")

    for r in records:
        table.add_row(
            str(r.get("reviewId")),
            str(r.get("decision")),
            str(r.get("commitHash") or "")[:12],
            str(r.get("role") or "-"),
            str(r.get("message") or "-"),
        )
    Console(width=max(console.width, 120)).print(table)
