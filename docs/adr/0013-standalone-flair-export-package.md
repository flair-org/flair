# ADR 0013: Standalone Zero-Dependency `flair-export` Package for Training Metrics

## Status
Accepted

## Context
`flair-cli` bundles heavy ML dependencies (`torch`, `tensorflow`, `onnx`, `tf2onnx`, `flwr`, `cryptography`, `paramiko`) and requires Python `>=3.11`. Meanwhile, training scripts need a lightweight, pluggable one-liner to emit **Staged Metrics** into `.flair/metrics.json` without pulling in `flair-cli`, scraping console logs, or manually re-entering values via `flair metrics set`.

## Decisions

1. **Extract `flair-export` into a Standalone Zero-Dependency Package**:
   - `flair-export` lives in its own repository (`flair-export`) with `requires-python = ">=3.9"` and zero third-party runtime dependencies, following the same decoupling model as `flair-zkp` (ADR 0010).
   - It strictly writes **Staged Metrics** to `.flair/metrics.json` (or an explicit `out=` / `--out` file) and never touches `.local_commits/`, model weights, `HEAD`, authentication, commit signing, or upload logic. The **4-Step Commit Lifecycle** (`add` → `params create` → `commit` → `push`) remains exclusively in `flair-cli`.

2. **Ultra-Lightweight Surface (No Manual Metric Flags)**:
   - **Python API**: Expose a single canonical function, `export_metrics(metrics=None, *, repo_dir=None, out=None, merge=False, strict=False, **kwargs) -> Path | None`.
   - **CLI**: Expose `flair-export [FILE|-]` (defaulting to `./metrics.json` when omitted) with only behavioral flags (`--merge`, `--repo-dir`, `--out`, `--strict`). Do **not** add manual metric flags (`--accuracy`, `--val-loss`, `--metric`, etc.); `flair metrics set` in `flair-cli` stays the manual command.

3. **Replace by Default; Merge Only When Requested**:
   - By default (`merge=False`), every export replaces the staged metrics file so a new evaluation run cannot silently inherit stale keys (such as an old `auc` or `recall`) from an earlier run.
   - Explicit merging (`merge=True` / `--merge`) preserves existing keys and **rejects malformed existing JSON** loudly instead of silently resetting it.
   - Both modes stamp UTC ISO-8601 `updatedAt` (`...Z`) and write atomically via a temporary file plus `os.replace`.
   - *Deliberate deviation*: This differs from `flair metrics set` / `flair metrics import`, which merge by default and warn-and-reset unreadable JSON.

4. **Workspace Discovery & Missing-Repo Safety**:
   - Walk upward from `cwd` (like Git locates `.git`) to locate `.flair/`, with an explicit `repo_dir` / `--repo-dir` override.
   - When `.flair/` is absent and no `out` path is specified, warn non-fatally and return `None` / exit `0` so an expensive training run does not crash at the final line; fail loudly only when `strict=True` / `--strict` is set. Never create surprise fallback files automatically.

5. **Open Flat Scalar Validation & Framework-Agnostic Duck-Typing**:
   - Preserve all metric keys verbatim (no silent aliasing such as `validation_loss` → `val_loss`), documenting the canonical snake_case names used by `flair_cli/cli/metrics.py` (`epoch`, `accuracy`, `val_loss`, `train_loss`, `precision`, `recall`, `f1`, `learning_rate`, `notes`) plus `num_examples` / `samples` used by `merge.py`.
   - Duck-type `.item()` and fall back to `.numpy().item()` (zero ML imports) to unwrap 0-D tensors and scalars from PyTorch, TensorFlow, ONNX/NumPy, and JAX. Do **not** auto-extract `[-1]` from Keras `History` objects, since `restore_best_weights=True` can make the last epoch misleading.
   - Skip `None` values, reject `NaN`/`Inf`, nested dicts/lists, and invalid canonical types (`epoch` non-negative `int`, `num_examples`/`samples` positive `int`, `learning_rate` finite `>= 0`, `notes` `str`, rejecting `bool` for numeric canonical keys) with `ValueError` / exit `1` regardless of `strict`.

## Considered Options
- **Add `flair metrics import --json` directly in `flair-cli`**: Rejected because training environments (PyTorch-only, JAX, TensorFlow, GPU nodes) should not install `flair-cli`'s full dependency tree just to stage metrics.
- **Merge by default to match `flair metrics set`**: Rejected because training scripts exporting a full evaluation result can silently retain stale metrics from a prior uncommitted run.
- **Strict allowlist of only the 9 `flair metrics set` fields**: Rejected because `flair metrics import` (MLflow), `merge.py` (`num_examples`/`samples`), `diff.py`, and `commit_signing.py` already support open metric maps.
- **Manual CLI flags (`--accuracy`, `--metric`, etc.) on `flair-export`**: Rejected to keep `flair-export` strictly focused on automated export from training runs and avoid duplicating `flair metrics set`.

## Consequences
- Any PyTorch, TensorFlow, Keras, ONNX, NumPy, or JAX training script can add a single `export_metrics(...)` call or run `flair-export` without installing `flair-cli`.
- Replace-by-default semantics prevent stale-metric leakage across uncommitted runs while preserving opt-in `--merge` for multi-stage evaluation scripts.
- `flair-export` stays decoupled from `flair-cli`'s release cadence and Python `>=3.11` requirement.
