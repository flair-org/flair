"""Bisect command group: non-destructive binary search for the first bad commit (ADR 0014).

Stores transient state in ``.flair/.bisect.json`` and reconstructs candidate weights in
temporary files without moving user branch tips or creating commits.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import List, Optional

import typer
from rich.console import Console

from .audit_cmd import _resolve_ref_including_tags
from .utils.reconstruction import reconstruct_verified_weights_to_file as _reconstruct_verified_weights_to_file
from .utils.data_fingerprint import compute_dataset_fingerprint
from .utils.eval_store import (
    evaluate_gates,
    load_evaluator,
    parse_threshold_specs,
    run_evaluator_subprocess,
    verify_evaluator_script_hash,
)
from .utils.local_commits import _get_commit_by_hash, _get_flair_dir
from .utils.sandbox import DEFAULT_TIMEOUT_SECONDS, SandboxUnavailableError, resolve_sandbox_plan
from .verify import _collect_lineage

app = typer.Typer(help="Binary-search commit history to find the first failing commit (non-destructive)")
console = Console()


def _bisect_file(flair_dir: Path) -> Path:
    return flair_dir / ".bisect.json"


def _load_state(flair_dir: Path) -> dict:
    path = _bisect_file(flair_dir)
    if not path.exists():
        raise FileNotFoundError("No active bisect session. Run 'flair bisect start --good <ref> --bad <ref>' first.")
    return json.loads(path.read_text(encoding="utf-8"))


def _save_state(flair_dir: Path, state: dict) -> None:
    _bisect_file(flair_dir).write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")


def _print_next_or_done(state: dict) -> tuple[bool, str]:
    """Return ``(done, commit_hash)`` and print bisect progress."""
    candidates: list[str] = state["candidates"]
    good_idx: int = state["goodIndex"]
    bad_idx: int = state["badIndex"]

    if bad_idx - good_idx <= 1:
        culprit = candidates[bad_idx]
        c_res = _get_commit_by_hash(culprit)
        msg = (c_res[0].get("message") or "") if c_res else ""
        console.print(f"[bold red]First bad commit:[/bold red] {culprit[:12]}... {msg}")
        console.print("[dim]Run 'flair bisect reset' when finished.[/dim]")
        return True, culprit

    mid_idx = (good_idx + bad_idx) // 2
    state["currentIndex"] = mid_idx
    mid_hash = candidates[mid_idx]
    remaining = bad_idx - good_idx - 1
    console.print(f"Bisecting: {remaining} commit(s) left to test (current midpoint: [cyan]{mid_hash[:12]}...[/cyan])")
    return False, mid_hash


@app.command("start")
def start(
    good: str = typer.Option(..., "--good", help="Known-good ancestor commit, tag, or branch"),
    bad: str = typer.Option(..., "--bad", help="Known-bad descendant commit, tag, or branch"),
) -> None:
    """Start a non-destructive bisect session between --good and --bad."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    if _bisect_file(flair_dir).exists():
        console.print("[red]A bisect session is already active. Run 'flair bisect reset' first.[/red]")
        raise typer.Exit(code=1)

    good_target = _resolve_ref_including_tags(good, flair_dir)
    bad_target = _resolve_ref_including_tags(bad, flair_dir)
    if good_target is None or bad_target is None:
        missing = good if good_target is None else bad
        console.print(f"[red]Ref '{missing}' not found.[/red]")
        raise typer.Exit(code=1)

    good_hash = str(good_target[0]["commitHash"])
    bad_hash = str(bad_target[0]["commitHash"])
    if good_hash == bad_hash:
        console.print("[red]--good and --bad must refer to different commits.[/red]")
        raise typer.Exit(code=1)

    lineage = _collect_lineage(bad_hash)
    ordered_hashes = [str(c["commitHash"]) for c, _ in lineage]
    if good_hash not in ordered_hashes:
        console.print("[red]--good commit is not an ancestor of --bad commit.[/red]")
        raise typer.Exit(code=1)

    start_idx = ordered_hashes.index(good_hash)
    candidates = ordered_hashes[start_idx:]

    state = {
        "version": 1,
        "good": good_hash,
        "bad": bad_hash,
        "candidates": candidates,
        "goodIndex": 0,
        "badIndex": len(candidates) - 1,
        "currentIndex": None,
        "history": [],
    }
    _print_next_or_done(state)
    _save_state(flair_dir, state)


def _mark_current(verdict: str) -> None:
    try:
        flair_dir = _get_flair_dir()
        state = _load_state(flair_dir)
    except Exception as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    curr_idx = state.get("currentIndex")
    if curr_idx is None:
        console.print("[yellow]Bisect already resolved. Run 'flair bisect reset'.[/yellow]")
        raise typer.Exit(code=0)

    commit_hash = state["candidates"][curr_idx]
    state["history"].append({"commit": commit_hash, "verdict": verdict})
    if verdict == "good":
        state["goodIndex"] = curr_idx
    else:
        state["badIndex"] = curr_idx

    done, _ = _print_next_or_done(state)
    if done:
        state["currentIndex"] = None
    _save_state(flair_dir, state)


@app.command("good")
def mark_good() -> None:
    """Mark the current midpoint commit as good."""
    _mark_current("good")


@app.command("bad")
def mark_bad() -> None:
    """Mark the current midpoint commit as bad."""
    _mark_current("bad")


@app.command("run")
def run_bisect(
    eval_name: str = typer.Option(..., "--eval", help="Registered evaluator name"),
    dataset: Path = typer.Option(..., "--dataset", help="Local evaluation dataset path"),
    min_gate: List[str] = typer.Option(None, "--min", help="Minimum gate '<metric>=<value>'"),
    max_gate: List[str] = typer.Option(None, "--max", help="Maximum gate '<metric>=<value>'"),
    timeout: Optional[float] = typer.Option(DEFAULT_TIMEOUT_SECONDS, "--timeout", help="Wall-clock timeout per run (seconds)"),
    sandbox: str = typer.Option("auto", "--sandbox", help="Sandbox backend: auto|bwrap|sandbox-exec|wsl-bwrap|job|none"),
    allow_unsandboxed: bool = typer.Option(False, "--allow-unsandboxed", help="Allow partial or unsandboxed run when strict isolation is unavailable"),
    max_memory_mb: Optional[int] = typer.Option(None, "--max-memory-mb", help="Optional memory limit in MB"),
    max_cpu_seconds: Optional[int] = typer.Option(None, "--max-cpu-seconds", help="Optional POSIX CPU time limit in seconds"),
    allow_dataset_mismatch: bool = typer.Option(False, "--allow-dataset-mismatch", help="Allow dataset mismatch"),
) -> None:
    """Automatically bisect by evaluating midpoint commits against gates inside a lightweight OS sandbox."""
    try:
        flair_dir = _get_flair_dir()
        state = _load_state(flair_dir)
        min_thresholds = parse_threshold_specs(list(min_gate or []), "--min")
        max_thresholds = parse_threshold_specs(list(max_gate or []), "--max")
        if not min_thresholds and not max_thresholds:
            raise ValueError("Provide at least one --min or --max gate for 'flair bisect run'.")
        eval_entry, script_path = load_evaluator(flair_dir, eval_name)
    except Exception as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)

    ok_script, reason_script = verify_evaluator_script_hash(eval_entry, script_path)
    if not ok_script:
        console.print(f"[red]✗ Evaluator integrity check failed: {reason_script}[/red]")
        raise typer.Exit(code=2)

    ds_manifest = compute_dataset_fingerprint(dataset)
    if ds_manifest["rootHash"] != eval_entry["datasetFingerprint"]["rootHash"] and not allow_dataset_mismatch:
        console.print("[red]✗ Dataset fingerprint mismatch.[/red]")
        raise typer.Exit(code=3)

    try:
        sandbox_plan = resolve_sandbox_plan(sandbox, allow_unsandboxed=allow_unsandboxed)
    except (SandboxUnavailableError, ValueError) as exc:
        console.print(f"[red]✗ Sandbox unavailable: {exc}[/red]")
        raise typer.Exit(code=2)

    if sandbox_plan.isolation_level == "strict":
        console.print(f"Sandbox: [green]{sandbox_plan.backend}[/green] (isolation: strict)")
    else:
        console.print(
            f"[yellow]⚠ Sandbox: {sandbox_plan.backend} (isolation: {sandbox_plan.isolation_level}) — "
            f"{sandbox_plan.reason}[/yellow]"
        )
    seed = int(eval_entry.get("seed", 42))

    while state.get("currentIndex") is not None:
        curr_idx = state["currentIndex"]
        curr_hash = state["candidates"][curr_idx]
        c_res = _get_commit_by_hash(curr_hash)
        if not c_res:
            console.print(f"[red]Commit {curr_hash[:12]}... not found locally.[/red]")
            raise typer.Exit(code=1)

        with tempfile.TemporaryDirectory() as tmp:
            try:
                model_path, _ = _reconstruct_verified_weights_to_file(c_res[0], c_res[1], Path(tmp))
                metrics, _, _ = run_evaluator_subprocess(
                    script_path,
                    model_path,
                    dataset,
                    seed,
                    timeout=timeout,
                    sandbox_plan=sandbox_plan,
                    max_memory_mb=max_memory_mb,
                    max_cpu_seconds=max_cpu_seconds,
                )
            except (Exception, SandboxUnavailableError) as exc:
                console.print(f"[red]✗ Failed evaluating {curr_hash[:12]}...: {exc}[/red]")
                raise typer.Exit(code=2)

        gates = evaluate_gates(
            metrics,
            eval_entry.get("metrics") or [],
            min_thresholds=min_thresholds,
            max_thresholds=max_thresholds,
        )
        passed = all(g["passed"] for g in gates)
        verdict = "good" if passed else "bad"
        summary = " ".join(f"{k}={v:.6g}" for k, v in sorted(metrics.items()))
        color = "green" if passed else "red"
        console.print(f"  {curr_hash[:12]}...  {summary}  -> [{color}]{verdict.upper()}[/{color}]")

        state["history"].append({"commit": curr_hash, "verdict": verdict, "metrics": metrics})
        if passed:
            state["goodIndex"] = curr_idx
        else:
            state["badIndex"] = curr_idx

        done, _ = _print_next_or_done(state)
        if done:
            state["currentIndex"] = None
        _save_state(flair_dir, state)


@app.command("reset")
def reset() -> None:
    """Clear transient bisect state (.flair/.bisect.json)."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    bf = _bisect_file(flair_dir)
    if bf.exists():
        bf.unlink()
        console.print("[green]✓ Bisect state reset.[/green]")
    else:
        console.print("[dim]No active bisect session.[/dim]")
