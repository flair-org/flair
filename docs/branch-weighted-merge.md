# Branch-Weighted Merge (`flair merge branch`)

> **Status:** Planned (deferred behind existing `flair merge create` / `flair merge list`; see ADR/spec roadmap).
> **Scope:** Local-first CLI command. Existing sibling-commit FedAvg (`flair merge create`, `flair merge list`) remains unchanged.

## 1. Purpose

`flair merge branch` combines the tip weights of two or more **diverged branches** using explicit scalar weights (linear weight averaging / "model soup"), producing a new `CHECKPOINT` commit whose `mergedParentHashes` records all contributing parent commits.

It fills a different gap than existing `flair merge create`:

| Aspect | `flair merge create` (existing) | `flair merge branch` (planned) |
| --- | --- | --- |
| **Input commits** | Sibling commits sharing the exact same `previousCommitHash` after a merge cursor | Tips of distinct branches that may have diverged many commits earlier |
| **Weighting** | Automatic via `metrics.num_examples` / `metrics.samples` (fallback `1.0`) | Explicit user-supplied weights (`--weights main:0.7,partner:0.3`), normalized if needed |
| **Aggregation engine** | Flower `FedAvg` via local `AsyncFederatedNode` | Direct element-wise weighted tensor average (same math, no cursor/sibling constraint) |
| **Best suited for** | Federated learning rounds from one base checkpoint | Blending two fine-tuned branches, partner experiments, or conservative roll-ins |

---

## 2. Planned CLI Syntax

```bash
# Dry-run compatibility and weight check (writes nothing)
flair merge branch partner-exp --weights main:0.7,partner-exp:0.3 --dry-run

# Execute merge into the currently checked-out branch
flair merge branch partner-exp --weights main:0.7,partner-exp:0.3 -m "Blend partner-exp into main"

# Equal-weight shortcut (defaults to 0.5 / 0.5 when --weights is omitted)
flair merge branch partner-exp
```

### Flags

- `<branch>`: Target branch name whose tip commit is merged into the current branch (`HEAD`).
- `--weights <spec>`: Comma-separated `<branch>:<weight>` pairs (e.g., `main:0.7,partner-exp:0.3`). Must contain strictly positive finite numbers; rejected if a branch is missing, duplicated, or non-positive. Non-unit sums either fail loudly or normalize explicitly (exact behavior printed in output).
- `--dry-run`: Reconstructs both tips, checks architecture/class-space/shape compatibility, prints the merge plan, and exits without writing a commit or moving `HEAD`.
- `-m, --message <msg>`: Commit message recorded on the resulting `CHECKPOINT` commit.

---

## 3. Execution Flow

1. **Resolve branch tips** for `HEAD` (current branch) and `<branch>`, verifying both commits exist locally and are complete.
2. **Reconstruct full parameter tensors** for each tip via `reconstruct_and_verify_chain(...)` (verifying `paramHash` and `reconstructedParamHash`).
3. **Run compatibility checks** (reusing the checks in `flair diff` / `merge.py`):
   - Matching `architectureHash`
   - Matching `classSpaceHash`
   - Identical parameter key sets
   - Matching tensor shapes and compatible dtypes for every parameter
   - Refuse immediately on any mismatch with an explicit reason.
4. **Compute weighted average** per tensor key:

$$
W_{\text{merged}}[k] = \frac{\sum_i w_i \, W_i[k]}{\sum_i w_i}
$$

5. **Write a new `CHECKPOINT` commit**:
   - `commitType: "CHECKPOINT"`, `artifactEncoding: "FULL_PARAMETERS"`, `status: "MERGER"`
   - `previousCommitHash`: current branch tip
   - `mergedParentHashes`: ordered hashes of all merged source commits (also recorded in `metadata.mergeWeights` and `metadata.mergeBranches`)
   - Losslessly compressed via `artifact_codec`, with fresh `paramHash`, `reconstructedParamHash`, and `chainHash`.
6. **Record governance metadata** (when signed/enforced):
   - Optional eval gate before moving a protected branch tip.
   - Event appended to `.flair/audit/log`.
7. **Post-merge guidance**: Always prompt the user to run `flair eval run` on the new merge commit — a compatible merge is *not* guaranteed to be an accurate or well-calibrated model.

---

## 4. Drawbacks & Known Failure Modes

Branch-weighted merge is mathematically simple, which is both its strength and its biggest trap. **Never treat a successful `flair merge branch` as proof that the merged model works.**

### 4.1 Non-convexity & Loss Barriers (Diverged Branches Break Easily)
Linear weight averaging works best when both models live in the **same local loss basin** (e.g., short fine-tunes from the same recent checkpoint). When two branches have diverged for many epochs, used different learning rates, optimizers, or datasets, the midpoint between two great models can land on a **high-loss ridge** and perform worse than *either* parent.

### 4.2 Permutation / Symmetry Mismatch
Two networks with identical architectures can represent identical functions with shuffled neurons, channels, or attention heads. Averaging across misaligned symmetries produces destructive interference (garbage activations), even though `architectureHash`, `classSpaceHash`, and tensor shapes match 100%.

### 4.3 BatchNorm & Running Statistics Corruption
Layers with non-gradient buffers (`running_mean`, `running_var`, `num_batches_tracked` in PyTorch BatchNorm, or similar stateful buffers) **do not average meaningfully**. Simply blending `running_mean` and `running_var` linearly breaks variance scaling and often causes catastrophic accuracy drops at inference time until statistics are recalibrated over real data.

### 4.4 Dtype, Precision, & Numerical Drift
- Averaging `float16` / `bfloat16` tensors directly risks rounding errors or overflow; promotion to `float32` during accumulation (then explicit casting back) is required, and casting introduces quantization differences.
- Mixing integer buffers (e.g., `num_batches_tracked`, step counters, embedding indices) with floating-point weights produces invalid states unless handled specially (e.g., kept from primary branch or taking max).
- Because the result is a fresh `CHECKPOINT` commit, it resets the delta chain and costs a full compressed snapshot on disk and in storage.

### 4.5 Silent Task Regression & Capability Dilution
Blending `0.7 * main + 0.3 * partner` can silently hurt critical edge cases or minority classes on `main` while barely moving aggregate metrics — or completely wash out a specialized skill learned on `partner`. Weighting by hand is trial-and-error unless paired with an evaluation gate (`flair eval run --compare`).

### 4.6 Uncalibrated Output Distributions & Missing Provenance of Weights
- Weighted averaging does **not** preserve probability calibration (temperature/confidence shifts).
- Unlike `flair merge create`, which ties weights to reported `num_examples`, manual weights (`0.7` / `0.3`) carry **no empirical justification** unless documented in the commit message, review record, and eval comparison.
- A partner branch trained on poisoned, noisy, or mislabeled data can inject subtle regressions even at a small weight (e.g., `0.1`).

### 4.7 Misleadingly Clean Compatibility Checks
Passing `architectureHash`, `classSpaceHash`, and shape checks only proves the tensors **can** be added together — it says nothing about:
- feature-space alignment,
- preprocessing/normalization consistency between branches,
- tokenization or label-ordering mismatches that share the same output count,
- optimizer or regularization differences.

### 4.8 Storage & Lineage Complexity
- Each branch-weighted merge creates a full `CHECKPOINT` commit (larger than a `DELTA` commit).
- It adds a second parent in `mergedParentHashes`, making linear history (`flair log`, `flair bisect`) harder to interpret because regressions can originate in either parent *or* from the interaction between them.
- Re-running a merge with different weights creates a new independent checkpoint commit rather than modifying history.

---

## 5. When to Use vs. When NOT to Use

**Good candidates:**
- Short, low-learning-rate fine-tunes forked from the same recent checkpoint ("model soup").
- Combining a conservative production branch (`main`) with a small weight of a validated incremental update (`0.85` / `0.15`), followed immediately by `flair eval run`.
- Controlled ablation experiments comparing blend ratios (e.g., `0.9/0.1`, `0.7/0.3`, `0.5/0.5`) on a held-out evaluation set.

**Poor candidates (prefer retraining, distillation, or continuing from one branch instead):**
- Branches trained from scratch independently (different random initializations).
- Branches trained for many epochs on very different data distributions or tasks.
- Models heavily reliant on BatchNorm / stateful running buffers without a post-merge recalibration pass.
- Any merge going to a protected/production branch without an **independent evaluation** (`evaluated-independent`) passing regression gates.

---

## 6. Recommended Safe Workflow

1. Run a compatibility check first:
   ```bash
   flair diff main partner-exp
   flair merge branch partner-exp --weights main:0.7,partner-exp:0.3 --dry-run
   ```
2. Perform the merge on a **temporary branch**, not directly on `main`:
   ```bash
   flair branch merge-test main
   flair checkout merge-test
   flair merge branch partner-exp --weights main:0.7,partner-exp:0.3 -m "Test blend 70/30"
   ```
3. Gate the merged commit with `flair eval run` against both parents:
   ```bash
   flair eval run --commit HEAD --eval holdout-v1 --compare main --max-regression accuracy=0.01
   ```
4. If the blend passes (and any required review/tag policy is satisfied), promote or tag the result. If it fails, inspect per-layer sensitivity or fall back to picking the better branch / fine-tuning from a single base.

---

## 7. Security Note

Loading `.pt` artifacts during reconstruction and merging must use `torch.load(..., weights_only=True)` (enforced in `flair_cli/cli/utils/param_io.py`) so an untrusted branch artifact cannot execute arbitrary pickle code during `--dry-run` or merge.

---

## 8. Related Docs

- [ADR 0004: Federated Merge Commit Structure, Strict Commit Types, and Provenance Signing](./adr/0004-federated-merge-commit-structure-and-signing.md)
- [ADR 0011: Parent-Chained Losslessly Compressed Delta Storage and Dual-Hash Signing](./adr/0011-parent-chained-compressed-delta-storage-and-dual-hashing.md)
- [GLOSSARY.md](../GLOSSARY.md)
