"""Audit command group: deterministic Audit Packs, event log export, release diff, local inventory.

Supports:
- ``flair audit <commit|tag|branch> [options]`` (default pack export via ``AuditGroup``)
- ``flair audit pack <commit|tag|branch> [options]`` (explicit alias)
- ``flair audit log [--since DATE] [--until DATE]``
- ``flair audit diff <tagA> <tagB>``
- ``flair audit inventory [--root <dir>]``
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, Optional

import click
import typer
from rich.console import Console
from rich.table import Table
from typer.core import TyperGroup

from .utils.reconstruction import reconstruct_verified_weights_to_file as _reconstruct_verified_weights_to_file
from .utils.audit_log import read_audit_log, verify_audit_log
from .utils.audit_pack import (
    VALID_FRAMEWORKS,
    _compute_diff_summary,
    _load_review_records,
    _load_tags,
    build_audit_pack,
)
from .utils.data_fingerprint import compute_dataset_fingerprint
from .utils.eval_store import (
    compare_metrics_within_tolerance,
    load_all_eval_records,
    load_evaluator,
    run_evaluator_subprocess,
    verify_evaluator_script_hash,
)
from .utils.local_commits import _get_commit_by_hash, _get_flair_dir
from .utils.sandbox import DEFAULT_TIMEOUT_SECONDS, SandboxUnavailableError, resolve_sandbox_plan
from .verify import _collect_lineage, _resolve_target_commit

console = Console()


class _AuditGroup(TyperGroup):
    """Allow ``flair audit <ref> ...`` directly alongside ``log``, ``diff``, and ``inventory``."""

    def resolve_command(self, ctx: click.Context, args: list[str]):
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            return "pack", self.commands["pack"], args
        return super().resolve_command(ctx, args)


app = typer.Typer(cls=_AuditGroup, help="Export verifiable Audit Packs, logs, release diffs, and local inventory")


def _resolve_ref_including_tags(ref: str, flair_dir: Path) -> tuple[dict[str, Any], Path] | None:
    """Resolve a tag in .flair/tags.json, or fall back to commit/branch resolution."""
    tags = _load_tags(flair_dir)
    for t in tags:
        if t.get("name") == ref:
            c_hash = t.get("commitHash")
            if c_hash:
                res = _get_commit_by_hash(str(c_hash))
                if res:
                    return res
            t_chain = t.get("chainHash")
            if t_chain:
                res = _resolve_target_commit(str(t_chain), flair_dir)
                if res:
                    return res
    return _resolve_target_commit(ref, flair_dir)


def _run_reproduction(
    flair_dir: Path,
    target_commit: tuple[dict[str, Any], Path],
    dataset: Optional[Path],
    tolerance: float,
    timeout: Optional[float],
    sandbox: str,
    allow_unsandboxed: bool,
    max_memory_mb: Optional[int],
    max_cpu_seconds: Optional[int],
) -> dict[str, Any]:
    commit_data, commit_dir = target_commit
    evals = [r for r in load_all_eval_records(flair_dir) if r.get("chainHash") == commit_data.get("chainHash")]
    if not evals:
        return {"check": "reproduce", "status": "WARN", "reason": "no stored evaluation record to reproduce"}
    if dataset is None:
        return {"check": "reproduce", "status": "FAIL", "reason": "--dataset <path> is required with --reproduce"}

    evals.sort(key=lambda r: r.get("startedAt") or "")
    rec = evals[-1]
    try:
        eval_entry, script_path = load_evaluator(flair_dir, rec["evaluatorName"])
        ok_script, reason_script = verify_evaluator_script_hash(eval_entry, script_path)
        if not ok_script:
            return {"check": "reproduce", "status": "FAIL", "reason": reason_script}
        ds_manifest = compute_dataset_fingerprint(dataset)
        if ds_manifest["rootHash"] != eval_entry["datasetFingerprint"]["rootHash"]:
            return {"check": "reproduce", "status": "FAIL", "reason": "dataset fingerprint mismatch during reproduction"}
        sandbox_plan = resolve_sandbox_plan(sandbox, allow_unsandboxed=allow_unsandboxed)
        with tempfile.TemporaryDirectory() as tmp:
            model_path, _ = _reconstruct_verified_weights_to_file(commit_data, commit_dir, Path(tmp))
            if sandbox_plan.isolation_level == "strict":
                console.print(f"Sandbox: [green]{sandbox_plan.backend}[/green] (isolation: strict)")
            else:
                console.print(
                    f"[yellow]⚠ --reproduce sandbox: {sandbox_plan.backend} (isolation: {sandbox_plan.isolation_level})[/yellow]"
                )
            metrics, _, _ = run_evaluator_subprocess(
                script_path,
                model_path,
                dataset,
                int(rec.get("seed", 42)),
                timeout=timeout,
                sandbox_plan=sandbox_plan,
                max_memory_mb=max_memory_mb,
                max_cpu_seconds=max_cpu_seconds,
            )
        within, drift = compare_metrics_within_tolerance(rec["metrics"], metrics, tolerance)
        if not within:
            return {"check": "reproduce", "status": "FAIL", "reason": f"reproduction mismatch: {drift}"}
        return {"check": "reproduce", "status": "PASS", "reason": f"matched stored result {rec['resultId']} within tolerance {tolerance:.1e} (sandbox: {sandbox_plan.backend}/{sandbox_plan.isolation_level})"}
    except (Exception, SandboxUnavailableError) as exc:
        return {"check": "reproduce", "status": "FAIL", "reason": str(exc)}


@app.command("pack")
def pack(
    ref: str = typer.Argument(..., help="Commit hash, prefix, tag, branch, or HEAD"),
    output: Path = typer.Option(Path("./audit-pack"), "--output", "-o", help="Output directory for the audit pack"),
    format_str: str = typer.Option("json,html", "--format", help="Comma-separated formats: json,html"),
    since: Optional[str] = typer.Option(None, "--since", help="Filter commits on/after ISO timestamp"),
    until: Optional[str] = typer.Option(None, "--until", help="Filter commits on/before ISO timestamp"),
    reproduce: bool = typer.Option(False, "--reproduce", help="Reconstruct weights and re-run latest evaluator"),
    dataset: Optional[Path] = typer.Option(None, "--dataset", help="Local dataset path for --reproduce"),
    tolerance: float = typer.Option(1e-6, "--tolerance", help="Metric comparison tolerance for --reproduce"),
    timeout: Optional[float] = typer.Option(DEFAULT_TIMEOUT_SECONDS, "--timeout", help="Wall-clock timeout (seconds) for --reproduce"),
    sandbox: str = typer.Option("auto", "--sandbox", help="Sandbox backend for --reproduce: auto|bwrap|sandbox-exec|wsl-bwrap|job|none"),
    allow_unsandboxed: bool = typer.Option(False, "--allow-unsandboxed", help="Allow partial or unsandboxed --reproduce when strict isolation is unavailable"),
    max_memory_mb: Optional[int] = typer.Option(None, "--max-memory-mb", help="Optional memory limit in MB for --reproduce"),
    max_cpu_seconds: Optional[int] = typer.Option(None, "--max-cpu-seconds", help="Optional POSIX CPU time limit in seconds for --reproduce"),
    framework: str = typer.Option("generic", "--framework", help="Section layout: generic|eu-ai-act|rbi"),
    redact: bool = typer.Option(False, "--redact", help="Strip names and free-text messages"),
) -> None:
    """Export a deterministic, verifiable Audit Pack for a model version."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    formats = {f.strip().lower() for f in format_str.split(",") if f.strip()}
    unsupported = formats - {"json", "html"}
    if not formats or unsupported:
        bad = ", ".join(sorted(unsupported)) if unsupported else "(empty)"
        console.print(f"[red]Unsupported --format value: {bad}. Supported in v1: json,html[/red]")
        raise typer.Exit(code=1)

    if framework not in VALID_FRAMEWORKS:
        console.print(f"[red]Unsupported --framework '{framework}'. Use: {', '.join(VALID_FRAMEWORKS)}[/red]")
        raise typer.Exit(code=1)

    try:
        target = _resolve_ref_including_tags(ref, flair_dir)
    except ValueError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)
    if target is None:
        console.print(f"[red]Ref '{ref}' not found.[/red]")
        raise typer.Exit(code=1)

    try:
        lineage = _collect_lineage(str(target[0]["commitHash"]))
    except ValueError as exc:
        console.print(f"[red]✗ Lineage error: {exc}[/red]")
        raise typer.Exit(code=1)

    repro_check = (
        _run_reproduction(
            flair_dir,
            target,
            dataset,
            tolerance,
            timeout,
            sandbox,
            allow_unsandboxed,
            max_memory_mb,
            max_cpu_seconds,
        )
        if reproduce
        else None
    )

    exit_code, manifest_hash, checks = build_audit_pack(
        flair_dir,
        lineage,
        output_dir=output,
        formats=formats,
        framework=framework,
        redacted=redact,
        since=since,
        until=until,
        reproduction=repro_check,
    )

    color = "green" if exit_code == 0 else ("yellow" if exit_code == 2 else "red")
    label = "PASS" if exit_code == 0 else ("WARN" if exit_code == 2 else "FAIL")
    console.print(f"[{color}]Audit pack written ({label})[/{color}] -> {output}")
    console.print(f"  Manifest SHA-256: {manifest_hash}")

    for c in checks:
        if c["status"] == "FAIL":
            console.print(f"  [red]FAIL[/red] {c['check']}: {c.get('reason')}")
        elif c["status"] == "WARN":
            console.print(f"  [yellow]WARN[/yellow] {c['check']}: {c.get('reason')}")

    raise typer.Exit(code=exit_code)


@app.command("log")
def export_log(
    since: Optional[str] = typer.Option(None, "--since", help="Filter entries on/after ISO timestamp"),
    until: Optional[str] = typer.Option(None, "--until", help="Filter entries on/before ISO timestamp"),
    out: Optional[Path] = typer.Option(None, "--out", "-o", help="Optional output file (JSON)"),
) -> None:
    """Verify and export the hash-chained .flair/audit/log event stream."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    ok, detail, _ = verify_audit_log(flair_dir)
    if not ok:
        console.print(f"[red]✗ Audit log integrity check failed: {detail}[/red]")
        raise typer.Exit(code=1)

    entries = read_audit_log(flair_dir, since=since, until=until)
    payload = json.dumps({"status": "PASS", "detail": detail, "entries": entries}, indent=2, sort_keys=True)
    if out:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(payload + "\n", encoding="utf-8")
        console.print(f"[green]✓ Exported {len(entries)} audit log event(s)[/green] -> {out}")
    else:
        typer.echo(payload)


@app.command("diff")
def audit_diff(
    ref_a: str = typer.Argument(..., help="Starting tag/commit/branch"),
    ref_b: str = typer.Argument(..., help="Ending tag/commit/branch"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Summarize release changes between two tags or commits (diffs, evals, reviews)."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    target_a = _resolve_ref_including_tags(ref_a, flair_dir)
    target_b = _resolve_ref_including_tags(ref_b, flair_dir)
    if target_a is None or target_b is None:
        missing = ref_a if target_a is None else ref_b
        console.print(f"[red]Ref '{missing}' not found.[/red]")
        raise typer.Exit(code=1)

    hash_a = str(target_a[0]["commitHash"])
    hash_b = str(target_b[0]["commitHash"])
    diff_summary = _compute_diff_summary(hash_a, hash_b)

    lineage_b = _collect_lineage(hash_b)
    seen_a = {str(c.get("commitHash")) for c, _ in _collect_lineage(hash_a)}
    between = [c for c, _ in lineage_b if str(c.get("commitHash")) not in seen_a]
    between_chains = {str(c.get("chainHash")) for c in between if c.get("chainHash")}
    reviews = _load_review_records(flair_dir, between_chains)
    evals = [r for r in load_all_eval_records(flair_dir) if r.get("chainHash") in between_chains]

    report = {
        "from": ref_a,
        "to": ref_b,
        "commitsBetween": [c.get("commitHash") for c in between],
        "diff": diff_summary,
        "evals": evals,
        "reviews": reviews,
    }
    if json_output:
        typer.echo(json.dumps(report, indent=2, sort_keys=True))
    else:
        console.print(f"[bold]Release diff:[/bold] {ref_a} → {ref_b}")
        console.print(f"  Commits between: {len(between)}")
        console.print(f"  Evaluations: {len(evals)}")
        console.print(f"  Reviews: {len(reviews)}")
        if diff_summary.get("error"):
            console.print(f"  [yellow]Diff warning: {diff_summary['error']}[/yellow]")
        elif diff_summary.get("architectureCompatible") is False:
            console.print("  [yellow]Architecture incompatible between refs.[/yellow]")


@app.command("inventory")
def inventory(
    root: Path = typer.Option(Path("."), "--root", help="Root directory to scan for local .flair/ repos"),
    json_output: bool = typer.Option(False, "--json", help="Emit JSON output"),
) -> None:
    """Scan local subdirectories for Flair repositories and report inventory metadata."""
    resolved = root.resolve()
    if not resolved.exists():
        console.print(f"[red]Root directory not found: {root}[/red]")
        raise typer.Exit(code=1)

    flair_dirs: list[Path] = []
    if (resolved / ".flair").is_dir():
        flair_dirs.append(resolved / ".flair")
    for child in sorted(resolved.rglob(".flair")):
        if child.is_dir() and child not in flair_dirs:
            flair_dirs.append(child)

    rows: list[dict[str, Any]] = []
    for fdir in flair_dirs:
        repo_path = fdir.parent
        repo_meta: dict[str, Any] = {}
        repo_file = fdir / "repo.json"
        if repo_file.exists():
            try:
                repo_meta = json.loads(repo_file.read_text(encoding="utf-8"))
            except Exception:
                repo_meta = {}
        tags = _load_tags(fdir)
        prod_tags = [t["name"] for t in tags if "prod" in str(t.get("name", "")).lower()]
        latest_tag = prod_tags[-1] if prod_tags else (tags[-1]["name"] if tags else "-")

        evals = load_all_eval_records(fdir)
        evals.sort(key=lambda r: r.get("startedAt") or "")
        last_eval = evals[-1] if evals else None

        reviews_dir = fdir / "reviews"
        review_count = len(list(reviews_dir.glob("*.json"))) if reviews_dir.exists() else 0

        rows.append(
            {
                "name": repo_meta.get("name") or repo_path.name,
                "path": str(repo_path),
                "owner": repo_meta.get("ownerAddress") or repo_meta.get("owner") or "unknown",
                "latestTag": latest_tag,
                "lastEvalDate": last_eval.get("startedAt") if last_eval else None,
                "lastEvalTier": last_eval.get("trustTier") if last_eval else "self-reported",
                "reviewCount": review_count,
            }
        )

    if json_output:
        typer.echo(json.dumps({"root": str(resolved), "repositories": rows}, indent=2, sort_keys=True))
        return

    if not rows:
        console.print(f"[dim]No Flair repositories found under {resolved}[/dim]")
        return

    table = Table(title="Local Model Repository Inventory")
    table.add_column("Repo", style="cyan", no_wrap=True)
    table.add_column("Owner", no_wrap=True)
    table.add_column("Tag", no_wrap=True)
    table.add_column("Last Eval", no_wrap=True)
    table.add_column("Tier", no_wrap=True)
    table.add_column("Reviews", no_wrap=True)

    for r in rows:
        owner = str(r["owner"])
        owner_short = owner if len(owner) <= 18 else f"{owner[:15]}..."
        table.add_row(
            str(r["name"]),
            owner_short,
            str(r["latestTag"]),
            str(r["lastEvalDate"] or "-"),
            str(r["lastEvalTier"]),
            str(r["reviewCount"]),
        )
    Console(width=max(console.width, 130)).print(table)
