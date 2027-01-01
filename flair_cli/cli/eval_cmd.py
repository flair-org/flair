"""Eval command group: reproducible, verifiable model evaluation (ADR 0014).

Subcommands:
- ``flair eval register`` — register an immutable evaluator script and dataset fingerprint.
- ``flair eval run`` — reconstruct weights, verify hashes, run evaluator (unsandboxed), apply gates.
- ``flair eval verify`` — statically verify or re-run stored Evaluation Records.
- ``flair eval list`` — list stored Evaluation Records with trust tiers and signers.
- ``flair eval show`` — show full details of a stored Evaluation Record.

Command-specific exit codes for ``flair eval run`` (offline, distinct from HTTP codes in errors.py):
- 0: completed and all gates passed
- 1: a gate failed
- 2: evaluator crashed, timed out, or returned invalid output
- 3: dataset fingerprint mismatch
- 4: nondeterminism beyond tolerance
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any, List, Optional

import typer
from rich.console import Console
from rich.table import Table

from .utils.artifact_codec import select_upload_artifact
from .utils.chain_hash import resolve_commit_artifact_hash
from .utils.data_fingerprint import compute_dataset_fingerprint
from .utils.eval_store import (
    capture_runtime_environment,
    compare_metrics_within_tolerance,
    create_and_save_eval_record,
    derive_trust_tier,
    evaluate_gates,
    find_eval_record,
    load_all_eval_records,
    load_evaluator,
    parse_threshold_specs,
    register_evaluator,
    run_evaluator_subprocess,
    verify_eval_record_static,
    verify_evaluator_script_hash,
)
from .utils.key_store import utc_now_iso
from .utils.local_commits import _get_commit_by_hash, _get_flair_dir
from .utils.param_io import _save_numpy_params, _save_pytorch_params
from .utils.reconstruction import reconstruct_and_verify_chain
from .utils.sandbox import DEFAULT_TIMEOUT_SECONDS, SandboxUnavailableError, resolve_sandbox_plan
from .verify import _collect_lineage, _infer_framework, _resolve_target_commit

app = typer.Typer(help="Register, run, and verify reproducible model evaluations")
console = Console()


def _reconstruct_verified_weights_to_file(
    commit_data: dict[str, Any],
    commit_dir: Path,
    tmp_dir: Path,
) -> tuple[Path, str]:
    """Reconstruct commit weights from nearest CHECKPOINT, verify hashes, and save to a temp file."""
    lineage = _collect_lineage(str(commit_data["commitHash"]))
    checkpoint_idx = None
    for idx in range(len(lineage) - 1, -1, -1):
        if lineage[idx][0].get("commitType") == "CHECKPOINT":
            checkpoint_idx = idx
            break
    if checkpoint_idx is None:
        raise ValueError("No ancestor CHECKPOINT commit found for parameter reconstruction.")

    chain_entries: list[tuple[dict[str, Any], Path]] = []
    for entry_data, entry_dir in lineage[checkpoint_idx:]:
        selected = select_upload_artifact(entry_data, entry_dir)
        if selected is None:
            raise ValueError(f"Artifact missing for commit {str(entry_data.get('commitHash'))[:16]}...")
        artifact_path, _ = selected
        meta = dict(entry_data)
        expected_hash = resolve_commit_artifact_hash(entry_data)
        if expected_hash:
            meta["paramHash"] = expected_hash
        chain_entries.append((meta, artifact_path))

    framework = _infer_framework(commit_data, commit_dir)
    params = reconstruct_and_verify_chain(chain_entries, framework=framework)

    if framework == "pytorch":
        model_path = tmp_dir / "reconstructed_model.pt"
        if not _save_pytorch_params(params, model_path):
            raise RuntimeError("Failed to serialize reconstructed PyTorch weights.")
    else:
        model_path = tmp_dir / "reconstructed_model.npz"
        if not _save_numpy_params(params, model_path):
            raise RuntimeError("Failed to serialize reconstructed NumPy weights.")

    return model_path, framework


def _latest_metrics_for_commit_eval(
    flair_dir: Path,
    chain_hash: str,
    evaluator_name: str,
) -> dict[str, float] | None:
    candidates = [
        r for r in load_all_eval_records(flair_dir)
        if r.get("chainHash") == chain_hash and r.get("evaluatorName") == evaluator_name
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda r: r.get("startedAt") or "")
    return candidates[-1].get("metrics")


@app.command("register")
def register(
    name: str = typer.Option(..., "--name", help="Unique evaluator name (cannot be overwritten)"),
    script: Path = typer.Option(..., "--script", help="Path to Python evaluator script exposing evaluate()"),
    dataset: Path = typer.Option(..., "--dataset", help="Path to evaluation dataset file or directory"),
    metric: List[str] = typer.Option(..., "--metric", help="Metric spec '<name>:<higher|lower>' (repeatable)"),
    seed: int = typer.Option(42, "--seed", help="Default deterministic seed"),
) -> None:
    """Register an immutable evaluator script and dataset fingerprint under .flair/evals/."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    framework = None
    repo_file = flair_dir / "repo.json"
    if repo_file.exists():
        try:
            repo_cfg = json.loads(repo_file.read_text(encoding="utf-8"))
            framework = (repo_cfg.get("metadata") or {}).get("framework") or repo_cfg.get("framework")
        except Exception:
            framework = None

    try:
        entry = register_evaluator(
            flair_dir,
            name=name,
            script_path=script,
            dataset_path=dataset,
            metric_specs=list(metric),
            seed=seed,
            framework=framework,
        )
    except (FileExistsError, FileNotFoundError, ValueError) as exc:
        console.print(f"[red]✗ Failed to register evaluator: {exc}[/red]")
        raise typer.Exit(code=1)

    console.print(f"[green]✓ Registered evaluator[/green] '{entry['name']}'")
    console.print(f"  Script SHA-256: {entry['scriptSha256'][:16]}...")
    console.print(f"  Dataset root hash: {entry['datasetFingerprint']['rootHash'][:16]}... ({entry['datasetFingerprint']['fileCount']} file(s))")
    metrics_summary = ", ".join(f"{m['name']}:{m['direction']}" for m in entry["metrics"])
    console.print(f"  Metrics: {metrics_summary}")
    console.print(f"  Seed: {entry['seed']}")


@app.command("run")
def run(
    commit: str = typer.Option("HEAD", "--commit", help="Target commit hash, prefix, branch, or HEAD"),
    eval_name: str = typer.Option(..., "--eval", help="Registered evaluator name"),
    dataset: Path = typer.Option(..., "--dataset", help="Path to local evaluation dataset"),
    repeat: int = typer.Option(1, "--repeat", help="Number of repeated runs to check determinism"),
    tolerance: float = typer.Option(1e-6, "--tolerance", help="Max allowed metric drift across repeats"),
    timeout: Optional[float] = typer.Option(DEFAULT_TIMEOUT_SECONDS, "--timeout", help="Wall-clock timeout per run (seconds)"),
    sandbox: str = typer.Option("auto", "--sandbox", help="Sandbox backend: auto|bwrap|sandbox-exec|wsl-bwrap|job|none"),
    allow_unsandboxed: bool = typer.Option(
        False,
        "--allow-unsandboxed",
        help="Allow running with partial (Windows Job Object) or no sandbox when strict isolation is unavailable",
    ),
    max_memory_mb: Optional[int] = typer.Option(None, "--max-memory-mb", help="Optional memory limit in MB"),
    max_cpu_seconds: Optional[int] = typer.Option(None, "--max-cpu-seconds", help="Optional POSIX CPU time limit in seconds"),
    compare: Optional[str] = typer.Option(None, "--compare", help="Compare metrics against another commit ref"),
    min_gate: List[str] = typer.Option(None, "--min", help="Minimum gate '<metric>=<value>' (repeatable)"),
    max_gate: List[str] = typer.Option(None, "--max", help="Maximum gate '<metric>=<value>' (repeatable)"),
    max_regression: List[str] = typer.Option(None, "--max-regression", help="Max regression vs --compare '<metric>=<delta>'"),
    allow_dataset_mismatch: bool = typer.Option(
        False,
        "--allow-dataset-mismatch",
        help="Proceed on dataset mismatch and mark result as 'unverified-dataset'",
    ),
) -> None:
    """Run a registered evaluator against a commit's reconstructed weights in a lightweight OS sandbox."""
    if repeat < 1:
        console.print("[red]--repeat must be >= 1[/red]")
        raise typer.Exit(code=2)

    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2)

    try:
        min_thresholds = parse_threshold_specs(list(min_gate or []), "--min")
        max_thresholds = parse_threshold_specs(list(max_gate or []), "--max")
        max_reg_thresholds = parse_threshold_specs(list(max_regression or []), "--max-regression")
    except ValueError as exc:
        console.print(f"[red]✗ Invalid gate specification: {exc}[/red]")
        raise typer.Exit(code=2)

    try:
        target = _resolve_target_commit(commit, flair_dir)
    except ValueError as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=2)
    if target is None:
        console.print(f"[red]Commit '{commit}' not found.[/red]")
        raise typer.Exit(code=2)
    commit_data, commit_dir = target
    short_hash = str(commit_data["commitHash"])[:16]

    try:
        eval_entry, script_path = load_evaluator(flair_dir, eval_name)
    except Exception as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=2)

    # 1. Verify evaluator script SHA-256 before executing anything.
    script_ok, script_reason = verify_evaluator_script_hash(eval_entry, script_path)
    if not script_ok:
        console.print(f"[red]✗ Evaluator integrity check failed: {script_reason}[/red]")
        raise typer.Exit(code=2)

    # 2. Verify dataset fingerprint (read-only hashing, before executing or resolving sandbox).
    try:
        actual_manifest = compute_dataset_fingerprint(dataset)
    except Exception as exc:
        console.print(f"[red]✗ Dataset error: {exc}[/red]")
        raise typer.Exit(code=3)

    expected_root = eval_entry["datasetFingerprint"]["rootHash"]
    actual_root = actual_manifest["rootHash"]
    dataset_verified = actual_root == expected_root
    if not dataset_verified:
        if not allow_dataset_mismatch:
            console.print(
                f"[red]✗ Dataset fingerprint mismatch for '{eval_name}': "
                f"expected {expected_root[:16]}..., got {actual_root[:16]}...[/red]"
            )
            raise typer.Exit(code=3)
        console.print(
            f"[yellow]⚠ Dataset fingerprint mismatch ({actual_root[:16]}... != {expected_root[:16]}...); "
            "marking result as unverified-dataset.[/yellow]"
        )
    else:
        console.print(f"Dataset fingerprint matches [cyan]{eval_name}[/cyan] ({actual_root[:12]}...)")

    # 2b. Resolve lightweight OS sandbox (fail closed if strict isolation unavailable).
    try:
        sandbox_plan = resolve_sandbox_plan(sandbox, allow_unsandboxed=allow_unsandboxed)
    except (SandboxUnavailableError, ValueError) as exc:
        console.print(f"[red]✗ Sandbox unavailable: {exc}[/red]")
        raise typer.Exit(code=2)
    sandbox_meta = sandbox_plan.to_metadata(
        timeout=timeout,
        max_memory_mb=max_memory_mb,
        max_cpu_seconds=max_cpu_seconds,
    )

    # 3. Reconstruct commit parameters and verify hashes into a temp file.
    with tempfile.TemporaryDirectory() as tmp:
        try:
            model_path, framework = _reconstruct_verified_weights_to_file(commit_data, commit_dir, Path(tmp))
        except Exception as exc:
            console.print(f"[red]✗ Reconstruction/hash verification failed for {short_hash}...: {exc}[/red]")
            raise typer.Exit(code=2)
        console.print(f"Reconstructed {short_hash}... parameter hash verified")

        # 4. Execute evaluator inside selected sandbox backend (ADR 0015).
        if sandbox_plan.isolation_level == "strict":
            console.print(f"Sandbox: [green]{sandbox_plan.backend}[/green] (isolation: strict, network blocked, read-only mounts)")
        else:
            console.print(
                f"[yellow]⚠ Sandbox: {sandbox_plan.backend} (isolation: {sandbox_plan.isolation_level}) — "
                f"{sandbox_plan.reason}[/yellow]"
            )

        seed = int(eval_entry.get("seed", 42))
        started_at = utc_now_iso()
        total_duration = 0.0
        baseline_run_metrics: dict[str, float] | None = None
        last_output_hash = ""

        for idx in range(1, repeat + 1):
            try:
                metrics, dur, out_hash = run_evaluator_subprocess(
                    script_path,
                    model_path,
                    dataset,
                    seed,
                    timeout=timeout,
                    sandbox_plan=sandbox_plan,
                    max_memory_mb=max_memory_mb,
                    max_cpu_seconds=max_cpu_seconds,
                )
            except (RuntimeError, SandboxUnavailableError) as exc:
                console.print(f"[red]✗ Run {idx}/{repeat} failed: {exc}[/red]")
                raise typer.Exit(code=2)

            total_duration += dur
            last_output_hash = out_hash

            if idx == 1:
                baseline_run_metrics = metrics
                summary = "  ".join(f"{k}={v:.6g}" for k, v in sorted(metrics.items()))
                console.print(f"Run 1/{repeat}  {summary}")
            else:
                assert baseline_run_metrics is not None
                within, drift_reason = compare_metrics_within_tolerance(baseline_run_metrics, metrics, tolerance)
                if not within:
                    console.print(f"[red]✗ Nondeterminism detected on run {idx}/{repeat}: {drift_reason}[/red]")
                    raise typer.Exit(code=4)
                is_exact = all(baseline_run_metrics[k] == metrics[k] for k in baseline_run_metrics)
                status_text = "identical" if is_exact else f"within tolerance ({tolerance:.1e})"
                console.print(f"Run {idx}/{repeat}  {status_text}")

        ended_at = utc_now_iso()
        assert baseline_run_metrics is not None

        # 5. Compare against --compare if supplied.
        baseline_metrics: dict[str, float] | None = None
        comparison_info: dict[str, Any] | None = None
        if compare:
            compare_target = _resolve_target_commit(compare, flair_dir)
            if compare_target is None:
                console.print(f"[red]✗ Compare commit '{compare}' not found.[/red]")
                raise typer.Exit(code=2)
            cmp_data, _ = compare_target
            cmp_chain = cmp_data.get("chainHash")
            if cmp_chain:
                baseline_metrics = _latest_metrics_for_commit_eval(flair_dir, str(cmp_chain), eval_name)
            if baseline_metrics is None:
                baseline_metrics = cmp_data.get("metrics") if isinstance(cmp_data.get("metrics"), dict) else None
            if baseline_metrics:
                deltas = {}
                for k, v in sorted(baseline_run_metrics.items()):
                    base_val = baseline_metrics.get(k)
                    if isinstance(base_val, (int, float)) and not isinstance(base_val, bool):
                        deltas[k] = v - float(base_val)
                comparison_info = {
                    "compareRef": compare,
                    "compareChainHash": cmp_chain,
                    "deltas": deltas,
                }

        # 6. Apply gates.
        gate_results = evaluate_gates(
            baseline_run_metrics,
            eval_entry.get("metrics") or [],
            min_thresholds=min_thresholds,
            max_thresholds=max_thresholds,
            max_regressions=max_reg_thresholds,
            baseline_metrics=baseline_metrics,
        )
        gates_passed = all(g["passed"] for g in gate_results)

        for g in gate_results:
            color = "green" if g["passed"] else "red"
            state = "PASS" if g["passed"] else "FAIL"
            detail = f" ({g['reason']})" if g.get("reason") else ""
            console.print(f"[{color}]{g['gate']} {g['metric']}={g['actual']}  {state}{detail}[/{color}]")

        if comparison_info:
            for k, delta in sorted(comparison_info["deltas"].items()):
                sign = "+" if delta >= 0 else ""
                console.print(f"  {k} {baseline_run_metrics[k]:.6g} ({sign}{delta:.6g} vs {compare})")

        # 7. Store signed sidecar Evaluation Record.
        env = capture_runtime_environment(framework=framework)
        record, _ = create_and_save_eval_record(
            flair_dir,
            commit_data=commit_data,
            evaluator_entry=eval_entry,
            metrics=baseline_run_metrics,
            dataset_root_hash=actual_root,
            dataset_verified=dataset_verified,
            seed=seed,
            repeat=repeat,
            tolerance=tolerance,
            started_at=started_at,
            ended_at=ended_at,
            duration_seconds=total_duration,
            output_hash=last_output_hash,
            environment=env,
            gates=gate_results,
            gates_passed=gates_passed,
            comparison=comparison_info,
            sandbox_meta=sandbox_meta,
        )

        signer_info = (
            f"signed by {record['signature']['keyFingerprint']}"
            if record.get("signature")
            else "unsigned"
        )
        console.print(
            f"Stored result [cyan]{record['resultId']}[/cyan]  "
            f"tier: [bold]{record['trustTier']}[/bold]  {signer_info}"
        )

        if not gates_passed:
            raise typer.Exit(code=1)


@app.command("verify")
def verify_eval(
    commit: str = typer.Argument(..., help="Commit ref whose evaluation result should be verified"),
    result_id: Optional[str] = typer.Option(None, "--result-id", help="Specific Evaluation Record ID"),
    rerun: bool = typer.Option(False, "--rerun", help="Re-execute evaluator locally and compare within tolerance"),
    dataset: Optional[Path] = typer.Option(None, "--dataset", help="Local dataset path (required for --rerun)"),
    tolerance: float = typer.Option(1e-6, "--tolerance", help="Metric comparison tolerance for --rerun"),
    timeout: Optional[float] = typer.Option(DEFAULT_TIMEOUT_SECONDS, "--timeout", help="Wall-clock timeout per run (seconds)"),
    sandbox: str = typer.Option("auto", "--sandbox", help="Sandbox backend: auto|bwrap|sandbox-exec|wsl-bwrap|job|none"),
    allow_unsandboxed: bool = typer.Option(False, "--allow-unsandboxed", help="Allow partial or unsandboxed run when strict isolation is unavailable"),
    max_memory_mb: Optional[int] = typer.Option(None, "--max-memory-mb", help="Optional memory limit in MB"),
    max_cpu_seconds: Optional[int] = typer.Option(None, "--max-cpu-seconds", help="Optional POSIX CPU time limit in seconds"),
) -> None:
    """Statically verify or re-run an Evaluation Record (upgrades tier on distinct trusted signer)."""
    try:
        flair_dir = _get_flair_dir()
        target = _resolve_target_commit(commit, flair_dir)
    except Exception as exc:
        console.print(f"[red]✗ {exc}[/red]")
        raise typer.Exit(code=1)
    if target is None:
        console.print(f"[red]Commit '{commit}' not found.[/red]")
        raise typer.Exit(code=1)
    commit_data, commit_dir = target

    if result_id:
        record = find_eval_record(flair_dir, result_id)
        if record is None:
            console.print(f"[red]Evaluation record '{result_id}' not found.[/red]")
            raise typer.Exit(code=1)
    else:
        matching = [r for r in load_all_eval_records(flair_dir) if r.get("chainHash") == commit_data.get("chainHash")]
        if not matching:
            console.print(f"[yellow]No evaluation records found for commit {str(commit_data['commitHash'])[:16]}...[/yellow]")
            raise typer.Exit(code=1)
        matching.sort(key=lambda r: r.get("startedAt") or "")
        record = matching[-1]

    ok, tier, detail = verify_eval_record_static(record, commit_data, flair_dir)
    if not ok:
        console.print(f"[red]✗ Static verification failed for {record.get('resultId')}: {detail}[/red]")
        raise typer.Exit(code=1)

    if not rerun:
        console.print(f"[green]✓ Static check passed[/green] for {record['resultId']} (tier: {tier} — {detail})")
        raise typer.Exit(code=0)

    if dataset is None:
        console.print("[red]--dataset <path> is required with --rerun.[/red]")
        raise typer.Exit(code=2)

    eval_entry, script_path = load_evaluator(flair_dir, record["evaluatorName"])
    script_ok, script_reason = verify_evaluator_script_hash(eval_entry, script_path)
    if not script_ok:
        console.print(f"[red]✗ Evaluator integrity check failed: {script_reason}[/red]")
        raise typer.Exit(code=2)

    actual_manifest = compute_dataset_fingerprint(dataset)
    if actual_manifest["rootHash"] != eval_entry["datasetFingerprint"]["rootHash"]:
        console.print("[red]✗ Dataset fingerprint mismatch during --rerun.[/red]")
        raise typer.Exit(code=3)

    try:
        sandbox_plan = resolve_sandbox_plan(sandbox, allow_unsandboxed=allow_unsandboxed)
    except (SandboxUnavailableError, ValueError) as exc:
        console.print(f"[red]✗ Sandbox unavailable: {exc}[/red]")
        raise typer.Exit(code=2)
    sandbox_meta = sandbox_plan.to_metadata(
        timeout=timeout,
        max_memory_mb=max_memory_mb,
        max_cpu_seconds=max_cpu_seconds,
    )

    with tempfile.TemporaryDirectory() as tmp:
        try:
            model_path, framework = _reconstruct_verified_weights_to_file(commit_data, commit_dir, Path(tmp))
        except Exception as exc:
            console.print(f"[red]✗ Reconstruction failed: {exc}[/red]")
            raise typer.Exit(code=2)

        if sandbox_plan.isolation_level == "strict":
            console.print(f"Sandbox: [green]{sandbox_plan.backend}[/green] (isolation: strict)")
        else:
            console.print(
                f"[yellow]⚠ Sandbox: {sandbox_plan.backend} (isolation: {sandbox_plan.isolation_level}) — "
                f"{sandbox_plan.reason}[/yellow]"
            )
        started_at = utc_now_iso()
        try:
            rerun_metrics, dur, out_hash = run_evaluator_subprocess(
                script_path,
                model_path,
                dataset,
                int(record.get("seed", 42)),
                timeout=timeout,
                sandbox_plan=sandbox_plan,
                max_memory_mb=max_memory_mb,
                max_cpu_seconds=max_cpu_seconds,
            )
        except (RuntimeError, SandboxUnavailableError) as exc:
            console.print(f"[red]✗ Re-run failed: {exc}[/red]")
            raise typer.Exit(code=2)
        ended_at = utc_now_iso()

    within, drift_reason = compare_metrics_within_tolerance(record["metrics"], rerun_metrics, tolerance)
    if not within:
        console.print(f"[red]✗ Re-run metrics did not match stored record {record['resultId']}: {drift_reason}[/red]")
        raise typer.Exit(code=4)

    new_record, _ = create_and_save_eval_record(
        flair_dir,
        commit_data=commit_data,
        evaluator_entry=eval_entry,
        metrics=rerun_metrics,
        dataset_root_hash=actual_manifest["rootHash"],
        dataset_verified=True,
        seed=int(record.get("seed", 42)),
        repeat=1,
        tolerance=tolerance,
        started_at=started_at,
        ended_at=ended_at,
        duration_seconds=dur,
        output_hash=out_hash,
        environment=capture_runtime_environment(framework=framework),
        gates=[],
        gates_passed=True,
        rerun_of=record["resultId"],
        sandbox_meta=sandbox_meta,
    )
    console.print(
        f"[green]✓ Re-run matched {record['resultId']}[/green] -> stored {new_record['resultId']} "
        f"(tier: [bold]{new_record['trustTier']}[/bold] — {new_record['trustTierReason']})"
    )


@app.command("list")
def list_evals(
    commit: Optional[str] = typer.Option(None, "--commit", help="Filter by commit ref"),
) -> None:
    """List stored Evaluation Records with trust tiers and signers."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    records = load_all_eval_records(flair_dir)
    if commit:
        target = _resolve_target_commit(commit, flair_dir)
        if target is None:
            console.print(f"[yellow]Commit '{commit}' not found.[/yellow]")
            raise typer.Exit(code=1)
        target_chain = target[0].get("chainHash")
        records = [r for r in records if r.get("chainHash") == target_chain]

    if not records:
        console.print("[dim]No evaluation records stored.[/dim]")
        raise typer.Exit(code=0)

    table = Table(title="Evaluation Records")
    table.add_column("Result ID", style="cyan", no_wrap=True)
    table.add_column("Commit", no_wrap=True)
    table.add_column("Evaluator", no_wrap=True)
    table.add_column("Tier", no_wrap=True)
    table.add_column("Isolation", no_wrap=True)
    table.add_column("Dataset", no_wrap=True)
    table.add_column("Signer", no_wrap=True)
    table.add_column("Gates", no_wrap=True)

    for rec in records:
        c_res = _get_commit_by_hash(str(rec.get("commitHash") or ""))
        tier = rec.get("trustTier") or "evaluated-local"
        if c_res:
            tier, _ = derive_trust_tier(rec, c_res[0], flair_dir)
        iso = (rec.get("sandbox") or {}).get("isolationLevel") or "none"
        signer_raw = rec["signature"]["keyFingerprint"] if isinstance(rec.get("signature"), dict) else "unsigned"
        signer = signer_raw if signer_raw == "unsigned" else f"{signer_raw[:19]}..."
        gates_label = "[green]PASS[/green]" if rec.get("gatesPassed", True) else "[red]FAIL[/red]"
        table.add_row(
            str(rec.get("resultId")),
            str(rec.get("commitHash") or "")[:12],
            str(rec.get("evaluatorName") or "-"),
            tier,
            iso,
            str(rec.get("datasetStatus") or "-"),
            signer,
            gates_label,
        )

    wide_console = Console(width=max(console.width, 140))
    wide_console.print(table)


@app.command("show")
def show_eval(
    result_id: str = typer.Argument(..., help="Evaluation Record ID or prefix"),
) -> None:
    """Display full details for a stored Evaluation Record."""
    try:
        flair_dir = _get_flair_dir()
    except typer.BadParameter as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    try:
        record = find_eval_record(flair_dir, result_id)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)

    if record is None:
        console.print(f"[red]Evaluation record '{result_id}' not found.[/red]")
        raise typer.Exit(code=1)

    c_res = _get_commit_by_hash(str(record.get("commitHash") or ""))
    if c_res:
        tier, reason = derive_trust_tier(record, c_res[0], flair_dir)
        record = dict(record)
        record["trustTier"] = tier
        record["trustTierReason"] = reason

    console.print(json.dumps(record, indent=2, sort_keys=True))
