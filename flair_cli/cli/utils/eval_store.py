"""Evaluator registry, unsandboxed runner, and signed Evaluation Record sidecars (ADR 0014).

Storage layout under ``.flair/evals/``:
- ``.flair/evals/<name>.json`` — immutable evaluator metadata (never overwritten).
- ``.flair/evals/scripts/<name>.py`` — verbatim copy of the registered evaluator script.
- ``.flair/evals/results/<result-id>.json`` — immutable signed Evaluation Record sidecars
  bound to ``chainHash`` and ``reconstructedParamHash``.
"""
from __future__ import annotations

import hashlib
import json
import math
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from .artifact_codec import compute_file_sha256
from .chain_hash import canonical_json_bytes, resolve_commit_artifact_hash
from .commit_signing import SSHAgentIdentity, _clean_fingerprint, load_ssh_agent_identities
from .data_fingerprint import compute_dataset_fingerprint
from .key_store import (
    evaluate_key_status_at,
    find_trusted_key,
    sign_domain_bytes,
    utc_now_iso,
    verify_ed25519_ssh_signature,
)

EVAL_RECORD_SIGNATURE_DOMAIN = "flair-eval-record-v1"
EVAL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VALID_DIRECTIONS = ("higher", "lower")


def get_evals_dir(flair_dir: Path) -> Path:
    return flair_dir / "evals"


def get_eval_scripts_dir(flair_dir: Path) -> Path:
    return get_evals_dir(flair_dir) / "scripts"


def get_eval_results_dir(flair_dir: Path) -> Path:
    return get_evals_dir(flair_dir) / "results"


def validate_eval_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or not EVAL_NAME_RE.match(clean):
        raise ValueError(
            f"Invalid evaluator name '{name}'. Use letters, digits, '.', '_', or '-' (starting with alphanumeric)."
        )
    return clean


def parse_metric_specs(raw_specs: list[str]) -> list[dict[str, str]]:
    """Parse ``--metric name:higher|lower`` entries."""
    if not raw_specs:
        raise ValueError("At least one --metric <name:higher|lower> specification is required.")
    seen: set[str] = set()
    parsed: list[dict[str, str]] = []
    for raw in raw_specs:
        if ":" not in raw:
            raise ValueError(f"Invalid metric spec '{raw}'. Expected '<name>:<higher|lower>'.")
        name, direction = raw.split(":", 1)
        name = name.strip()
        direction = direction.strip().lower()
        if not name:
            raise ValueError(f"Metric name cannot be empty in '{raw}'.")
        if direction not in VALID_DIRECTIONS:
            raise ValueError(f"Invalid direction '{direction}' for metric '{name}'. Use 'higher' or 'lower'.")
        if name in seen:
            raise ValueError(f"Duplicate metric specification '{name}'.")
        seen.add(name)
        parsed.append({"name": name, "direction": direction})
    return parsed


def parse_threshold_specs(raw_specs: list[str], flag_name: str) -> dict[str, float]:
    """Parse ``metric=value`` gate flags."""
    result: dict[str, float] = {}
    for raw in raw_specs:
        if "=" not in raw:
            raise ValueError(f"Invalid {flag_name} spec '{raw}'. Expected '<metric>=<number>'.")
        name, raw_val = raw.split("=", 1)
        name = name.strip()
        if not name:
            raise ValueError(f"Metric name cannot be empty in '{raw}'.")
        try:
            val = float(raw_val.strip())
        except ValueError as exc:
            raise ValueError(f"Invalid numeric value '{raw_val}' in {flag_name} '{raw}'.") from exc
        if not math.isfinite(val):
            raise ValueError(f"Threshold value must be finite in {flag_name} '{raw}'.")
        result[name] = val
    return result


def capture_runtime_environment(framework: str | None = None) -> dict[str, Any]:
    """Capture lightweight runtime environment metadata for eval records."""
    packages: dict[str, str | None] = {}
    device = "cpu"
    for pkg in ("numpy", "torch", "tensorflow", "onnx", "zstandard"):
        try:
            mod = __import__(pkg)
            packages[pkg] = getattr(mod, "__version__", None)
            if pkg == "torch" and hasattr(mod, "cuda") and mod.cuda.is_available():
                device = "cuda"
        except Exception:
            packages[pkg] = None

    return {
        "pythonVersion": platform.python_version(),
        "platform": platform.platform(),
        "framework": framework,
        "device": device,
        "packages": packages,
    }


def register_evaluator(
    flair_dir: Path,
    *,
    name: str,
    script_path: Path,
    dataset_path: Path,
    metric_specs: list[str],
    seed: int = 42,
    framework: str | None = None,
) -> dict[str, Any]:
    """Register an immutable evaluator script and dataset fingerprint under ``.flair/evals/``."""
    eval_name = validate_eval_name(name)
    evals_dir = get_evals_dir(flair_dir)
    scripts_dir = get_eval_scripts_dir(flair_dir)

    meta_path = evals_dir / f"{eval_name}.json"
    dest_script = scripts_dir / f"{eval_name}.py"

    if meta_path.exists() or dest_script.exists():
        raise FileExistsError(
            f"Evaluator '{eval_name}' already exists and cannot be overwritten. "
            "Register a new versioned name instead."
        )

    if not script_path.exists() or not script_path.is_file():
        raise FileNotFoundError(f"Evaluator script not found: {script_path}")

    metrics = parse_metric_specs(metric_specs)
    dataset_manifest = compute_dataset_fingerprint(dataset_path)
    script_sha256 = compute_file_sha256(script_path)

    evals_dir.mkdir(parents=True, exist_ok=True)
    scripts_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(script_path, dest_script)

    entry: dict[str, Any] = {
        "version": 1,
        "name": eval_name,
        "scriptFile": f"scripts/{eval_name}.py",
        "scriptSha256": script_sha256,
        "metrics": metrics,
        "seed": seed,
        "datasetFingerprint": {
            "rootHash": dataset_manifest["rootHash"],
            "fileCount": dataset_manifest["fileCount"],
            "totalBytes": dataset_manifest["totalBytes"],
            "files": dataset_manifest["files"],
        },
        "runtime": capture_runtime_environment(framework=framework),
        "registeredAt": utc_now_iso(),
    }

    with open(meta_path, "w", encoding="utf-8") as f:
        json.dump(entry, f, indent=2, sort_keys=True)

    return entry


def load_evaluator(flair_dir: Path, name: str) -> tuple[dict[str, Any], Path]:
    eval_name = validate_eval_name(name)
    evals_dir = get_evals_dir(flair_dir)
    meta_path = evals_dir / f"{eval_name}.json"
    if not meta_path.exists():
        raise FileNotFoundError(f"Evaluator '{eval_name}' is not registered.")
    entry = json.loads(meta_path.read_text(encoding="utf-8"))
    script_path = evals_dir / entry["scriptFile"]
    return entry, script_path


def verify_evaluator_script_hash(entry: dict[str, Any], script_path: Path) -> tuple[bool, str]:
    if not script_path.exists():
        return False, f"evaluator script missing: {script_path}"
    expected = entry.get("scriptSha256")
    actual = compute_file_sha256(script_path)
    if actual != expected:
        return False, f"evaluator script SHA-256 mismatch (expected {str(expected)[:16]}..., got {actual[:16]}...)"
    return True, "ok"


# Inline bootstrap executed inside the selected SandboxPlan (ADR 0015).
_RUNNER_BOOTSTRAP = r"""
import importlib.util
import json
import math
import os
import sys

def _apply_posix_limits():
    try:
        import resource
    except ImportError:
        return
    cpu_sec = int(os.environ.get("FLAIR_SANDBOX_MAX_CPU_SECONDS") or "0")
    if cpu_sec > 0:
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_sec, cpu_sec))
    mem_mb = int(os.environ.get("FLAIR_SANDBOX_MAX_MEMORY_MB") or "0")
    if mem_mb > 0:
        limit_bytes = mem_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit_bytes, limit_bytes))

def main():
    _apply_posix_limits()
    script_path = sys.argv[1]
    model_path = sys.argv[2]
    dataset_path = sys.argv[3]
    seed = int(sys.argv[4])

    spec = importlib.util.spec_from_file_location("flair_user_evaluator", script_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load evaluator module from {script_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    evaluate_fn = getattr(module, "evaluate", None)
    if not callable(evaluate_fn):
        raise RuntimeError("Evaluator script must expose evaluate(model_path, dataset_path, seed).")

    result = evaluate_fn(model_path, dataset_path, seed)
    if not isinstance(result, dict) or not result:
        raise RuntimeError("evaluate() must return a non-empty dict of numeric metrics.")

    clean = {}
    for k, v in result.items():
        if not isinstance(k, str) or not k:
            raise RuntimeError(f"Invalid metric key: {k!r}")
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise RuntimeError(f"Metric '{k}' must be a real number, got {type(v).__name__}.")
        fv = float(v)
        if not math.isfinite(fv):
            raise RuntimeError(f"Metric '{k}' must be finite, got {v!r}.")
        clean[k] = fv

    print("__FLAIR_EVAL_RESULT__" + json.dumps(clean, sort_keys=True))

if __name__ == "__main__":
    main()
"""


def run_evaluator_subprocess(
    script_path: Path,
    model_path: Path,
    dataset_path: Path,
    seed: int,
    *,
    timeout: float | None = 300.0,
    sandbox_plan: Any = None,
    max_memory_mb: int | None = None,
    max_cpu_seconds: int | None = None,
) -> tuple[dict[str, float], float, str]:
    """Execute an evaluator script inside ``sandbox_plan`` (defaults to strict auto-detect).

    Returns ``(metrics_dict, duration_seconds, raw_output_sha256)``.
    Raises ``SandboxUnavailableError`` if strict isolation is unavailable and disallowed,
    or ``RuntimeError`` on crash, timeout, or invalid output.
    """
    from .sandbox import resolve_sandbox_plan, run_python_in_sandbox

    plan = sandbox_plan if sandbox_plan is not None else resolve_sandbox_plan("auto", allow_unsandboxed=False)
    rc, stdout, stderr, duration = run_python_in_sandbox(
        plan=plan,
        bootstrap_code=_RUNNER_BOOTSTRAP,
        script_path=script_path,
        model_path=model_path,
        dataset_path=dataset_path,
        seed=seed,
        timeout=timeout,
        max_memory_mb=max_memory_mb,
        max_cpu_seconds=max_cpu_seconds,
    )

    combined = (stdout or "") + (stderr or "")
    output_hash = hashlib.sha256(combined.encode("utf-8", errors="replace")).hexdigest()

    if rc != 0:
        detail = (stderr or stdout or "").strip()
        raise RuntimeError(f"Evaluator exited with code {rc}: {detail}")

    marker = "__FLAIR_EVAL_RESULT__"
    payload_line = None
    for line in (stdout or "").splitlines():
        if line.startswith(marker):
            payload_line = line[len(marker):]
    if payload_line is None:
        raise RuntimeError("Evaluator did not emit valid metric JSON.")

    try:
        parsed = json.loads(payload_line)
    except Exception as exc:
        raise RuntimeError(f"Failed to parse evaluator JSON output: {exc}") from exc

    if not isinstance(parsed, dict) or not parsed:
        raise RuntimeError("Evaluator returned empty or invalid metrics object.")

    metrics: dict[str, float] = {}
    for k, v in parsed.items():
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(float(v)):
            raise RuntimeError(f"Metric '{k}' has invalid value: {v!r}")
        metrics[k] = float(v)

    return metrics, duration, output_hash


def compare_metrics_within_tolerance(
    baseline: dict[str, float],
    candidate: dict[str, float],
    tolerance: float,
) -> tuple[bool, str]:
    if set(baseline.keys()) != set(candidate.keys()):
        return False, f"metric key mismatch: {sorted(baseline.keys())} vs {sorted(candidate.keys())}"
    for key in sorted(baseline.keys()):
        diff = abs(baseline[key] - candidate[key])
        if diff > tolerance:
            return False, f"metric '{key}' differed by {diff:.3e} (> tolerance {tolerance:.3e})"
    return True, "ok"


def evaluate_gates(
    metrics: dict[str, float],
    metric_defs: list[dict[str, str]],
    *,
    min_thresholds: dict[str, float] | None = None,
    max_thresholds: dict[str, float] | None = None,
    max_regressions: dict[str, float] | None = None,
    baseline_metrics: dict[str, float] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate min, max, and regression gates. Returns list of gate check results."""
    directions = {m["name"]: m["direction"] for m in metric_defs}
    checks: list[dict[str, Any]] = []

    for name, threshold in (min_thresholds or {}).items():
        val = metrics.get(name)
        passed = val is not None and val >= threshold
        checks.append(
            {
                "gate": "min",
                "metric": name,
                "threshold": threshold,
                "actual": val,
                "passed": passed,
                "reason": None if passed else f"{name}={val} < min {threshold}",
            }
        )

    for name, threshold in (max_thresholds or {}).items():
        val = metrics.get(name)
        passed = val is not None and val <= threshold
        checks.append(
            {
                "gate": "max",
                "metric": name,
                "threshold": threshold,
                "actual": val,
                "passed": passed,
                "reason": None if passed else f"{name}={val} > max {threshold}",
            }
        )

    for name, max_delta in (max_regressions or {}).items():
        val = metrics.get(name)
        base = (baseline_metrics or {}).get(name)
        if val is None or base is None:
            checks.append(
                {
                    "gate": "max-regression",
                    "metric": name,
                    "threshold": max_delta,
                    "actual": val,
                    "baseline": base,
                    "passed": False,
                    "reason": f"missing baseline or actual value for '{name}'",
                }
            )
            continue
        direction = directions.get(name, "higher")
        regression = (base - val) if direction == "higher" else (val - base)
        passed = regression <= max_delta
        checks.append(
            {
                "gate": "max-regression",
                "metric": name,
                "threshold": max_delta,
                "actual": val,
                "baseline": base,
                "regression": regression,
                "passed": passed,
                "reason": None if passed else f"{name} regressed by {regression:.6f} (> {max_delta})",
            }
        )

    return checks


def compute_eval_record_hash(record_body: dict[str, Any]) -> str:
    """Compute immutable SHA-256 content hash of an Evaluation Record body.

    Excludes mutable lookup/display fields (``commitHash``, ``signature``, ``resultId``,
    ``recordHash``, ``trustTier``, ``trustTierReason``) so sidecars stay verifiable
    across Commit Hash Reconciliation and key-trust updates.
    """
    excluded = {"commitHash", "signature", "resultId", "recordHash", "trustTier", "trustTierReason"}
    immutable = {k: v for k, v in record_body.items() if k not in excluded}
    return hashlib.sha256(canonical_json_bytes(immutable)).hexdigest()


def build_eval_signature_payload(record_hash: str, signed_at: str) -> dict[str, Any]:
    return {
        "domain": EVAL_RECORD_SIGNATURE_DOMAIN,
        "recordHash": record_hash,
        "signedAt": signed_at,
    }


def derive_trust_tier(
    record: dict[str, Any],
    commit_data: dict[str, Any],
    flair_dir: Path,
) -> tuple[str, str]:
    """Derive ``Metric Trust Tier`` for an Evaluation Record.

    Returns ``(tier, reason)`` where ``tier`` is ``"evaluated-independent"`` or ``"evaluated-local"``.
    ``evaluated-independent`` requires a valid, trusted, unrevoked eval signature whose
    key fingerprint differs from the commit signer's key fingerprint.
    """
    sig = record.get("signature")
    if not sig or not isinstance(sig, dict):
        return "evaluated-local", "unsigned evaluation record"

    eval_fp = sig.get("keyFingerprint")
    signed_at = sig.get("signedAt")
    sig_hex = sig.get("signature")
    if not eval_fp or not signed_at or not sig_hex:
        return "evaluated-local", "incomplete evaluation signature"

    entry = find_trusted_key(flair_dir, eval_fp)
    trusted_ok, trust_reason = evaluate_key_status_at(entry, signed_at)
    if not trusted_ok:
        return "evaluated-local", f"evaluator key not trusted ({trust_reason})"

    assert entry is not None
    sig_payload = build_eval_signature_payload(record["recordHash"], signed_at)
    if not verify_ed25519_ssh_signature(entry["publicKey"], canonical_json_bytes(sig_payload), sig_hex):
        return "evaluated-local", "evaluation signature invalid"

    commit_sig = commit_data.get("localSignature")
    commit_fp = commit_sig.get("keyFingerprint") if isinstance(commit_sig, dict) else None
    if not commit_fp:
        # Commit itself was unsigned, so a different trusted identity signing the eval
        # cannot prove separation from an anonymous committer -> remain conservative or independent?
        # Spec Q12: eval signer key fingerprint != commit signer's key fingerprint (both trusted).
        return "evaluated-local", "commit is unsigned (no distinct commit signer identity to compare)"

    if _clean_fingerprint(eval_fp) == _clean_fingerprint(commit_fp):
        return "evaluated-local", "signed by same identity as commit"

    return "evaluated-independent", f"signed by {eval_fp} (distinct from commit signer {commit_fp})"


def create_and_save_eval_record(
    flair_dir: Path,
    *,
    commit_data: dict[str, Any],
    evaluator_entry: dict[str, Any],
    metrics: dict[str, float],
    dataset_root_hash: str,
    dataset_verified: bool,
    seed: int,
    repeat: int,
    tolerance: float,
    started_at: str,
    ended_at: str,
    duration_seconds: float,
    output_hash: str,
    environment: dict[str, Any],
    gates: list[dict[str, Any]],
    gates_passed: bool,
    comparison: dict[str, Any] | None = None,
    identity: SSHAgentIdentity | None = None,
    rerun_of: str | None = None,
    sandbox_meta: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Path]:
    """Build, optionally sign, and persist an immutable Evaluation Record sidecar."""
    chain_hash = commit_data.get("chainHash")
    if not chain_hash:
        raise ValueError("Target commit is missing required 'chainHash'.")

    effective_sandbox = sandbox_meta or {
        "backend": "none",
        "isolationLevel": "none",
        "networkBlocked": False,
        "readonlyMounts": False,
        "reason": "no sandbox metadata provided",
        "limits": {},
    }

    record: dict[str, Any] = {
        "version": 1,
        "domain": EVAL_RECORD_SIGNATURE_DOMAIN,
        "chainHash": str(chain_hash),
        "reconstructedParamHash": commit_data.get("reconstructedParamHash"),
        "artifactHash": resolve_commit_artifact_hash(commit_data),
        "commitHash": str(commit_data.get("commitHash")),  # non-signed lookup pointer
        "evaluatorName": evaluator_entry["name"],
        "evaluatorSha256": evaluator_entry["scriptSha256"],
        "datasetRootHash": dataset_root_hash,
        "datasetStatus": "verified" if dataset_verified else "unverified-dataset",
        "seed": seed,
        "repeat": repeat,
        "tolerance": tolerance,
        "metrics": {k: metrics[k] for k in sorted(metrics.keys())},
        "environment": environment,
        "startedAt": started_at,
        "endedAt": ended_at,
        "durationSeconds": round(duration_seconds, 6),
        "exitStatus": 0 if gates_passed else 1,
        "outputHash": output_hash,
        "gates": gates,
        "gatesPassed": gates_passed,
        "comparison": comparison,
        "rerunOf": rerun_of,
        "executionMode": effective_sandbox.get("backend") or "none",
        "sandbox": effective_sandbox,
    }

    record_hash = compute_eval_record_hash(record)
    record["recordHash"] = record_hash
    record["resultId"] = record_hash[:16]

    active_identity = identity
    if active_identity is None:
        identities = load_ssh_agent_identities()
        if identities:
            active_identity = identities[0]

    if active_identity is not None:
        signed_at = utc_now_iso()
        sig_payload = build_eval_signature_payload(record_hash, signed_at)
        sig_hex = sign_domain_bytes(canonical_json_bytes(sig_payload), active_identity)
        record["signature"] = {
            "algorithm": "ssh-ed25519",
            "keyFingerprint": active_identity.fingerprint,
            "signature": sig_hex,
            "signedAt": signed_at,
            "domain": EVAL_RECORD_SIGNATURE_DOMAIN,
        }
    else:
        record["signature"] = None

    tier, tier_reason = derive_trust_tier(record, commit_data, flair_dir)
    record["trustTier"] = tier
    record["trustTierReason"] = tier_reason

    results_dir = get_eval_results_dir(flair_dir)
    results_dir.mkdir(parents=True, exist_ok=True)
    result_path = results_dir / f"{record['resultId']}.json"
    if not result_path.exists():
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2, sort_keys=True)
    else:
        # Handle rare identical content re-run with a deterministic suffix derived from timestamp/signer
        unique_id = hashlib.sha256(
            canonical_json_bytes({"recordHash": record_hash, "signature": record.get("signature"), "startedAt": started_at})
        ).hexdigest()[:16]
        record["resultId"] = unique_id
        result_path = results_dir / f"{unique_id}.json"
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(record, f, indent=2, sort_keys=True)

    return record, result_path


def load_all_eval_records(flair_dir: Path) -> list[dict[str, Any]]:
    results_dir = get_eval_results_dir(flair_dir)
    if not results_dir.exists():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(results_dir.glob("*.json")):
        try:
            records.append(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            continue
    return records


def find_eval_record(flair_dir: Path, result_id: str) -> dict[str, Any] | None:
    results_dir = get_eval_results_dir(flair_dir)
    if not results_dir.exists():
        return None
    direct = results_dir / f"{result_id}.json"
    if direct.exists():
        return json.loads(direct.read_text(encoding="utf-8"))
    matches = []
    for rec in load_all_eval_records(flair_dir):
        if str(rec.get("resultId", "")).startswith(result_id) or str(rec.get("recordHash", "")).startswith(result_id):
            matches.append(rec)
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise ValueError(f"Ambiguous eval result ID '{result_id}'.")
    return None


def verify_eval_record_static(
    record: dict[str, Any],
    commit_data: dict[str, Any],
    flair_dir: Path,
) -> tuple[bool, str, str]:
    """Statically verify an Evaluation Record.

    Returns ``(ok, tier, detail)``.
    """
    recorded_hash = record.get("recordHash")
    if not recorded_hash:
        return False, "evaluated-local", "missing recordHash"
    expected_hash = compute_eval_record_hash(record)
    if recorded_hash != expected_hash:
        return False, "evaluated-local", "eval record content hash mismatch (tampered)"

    if record.get("chainHash") != commit_data.get("chainHash"):
        return False, "evaluated-local", "eval record chainHash does not match target commit"

    if record.get("reconstructedParamHash") != commit_data.get("reconstructedParamHash"):
        return False, "evaluated-local", "eval record reconstructedParamHash does not match target commit"

    try:
        eval_entry, script_path = load_evaluator(flair_dir, record["evaluatorName"])
    except Exception as exc:
        return False, "evaluated-local", str(exc)

    if eval_entry.get("scriptSha256") != record.get("evaluatorSha256"):
        return False, "evaluated-local", "eval record evaluatorSha256 does not match registered evaluator"

    script_ok, script_reason = verify_evaluator_script_hash(eval_entry, script_path)
    if not script_ok:
        return False, "evaluated-local", script_reason

    sig = record.get("signature")
    if sig:
        fp = sig.get("keyFingerprint")
        signed_at = sig.get("signedAt")
        sig_hex = sig.get("signature")
        entry = find_trusted_key(flair_dir, fp or "")
        trusted_ok, trust_reason = evaluate_key_status_at(entry, signed_at)
        if not trusted_ok:
            return False, "evaluated-local", f"eval signer key {fp}: {trust_reason}"
        assert entry is not None
        sig_payload = build_eval_signature_payload(recorded_hash, signed_at)
        if not verify_ed25519_ssh_signature(entry["publicKey"], canonical_json_bytes(sig_payload), sig_hex or ""):
            return False, "evaluated-local", f"eval signature verification failed for {fp}"

    tier, tier_reason = derive_trust_tier(record, commit_data, flair_dir)
    return True, tier, tier_reason


def reconcile_eval_record_pointers(flair_dir: Path, commit_hash_map: dict[str, str]) -> None:
    """Update only the non-signed ``commitHash`` lookup pointer in eval sidecars after push reconciliation."""
    if not commit_hash_map:
        return
    results_dir = get_eval_results_dir(flair_dir)
    if not results_dir.exists():
        return
    for path in results_dir.glob("*.json"):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
            old_hash = rec.get("commitHash")
            if old_hash in commit_hash_map:
                rec["commitHash"] = commit_hash_map[old_hash]
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(rec, f, indent=2, sort_keys=True)
        except Exception:
            continue
