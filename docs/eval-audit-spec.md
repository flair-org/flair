# Flair CLI Reconciled Design Spec: `eval`, `audit`, and Supporting Commands

> **Status:** Accepted design (local-first CLI implemented; `flair eval` and sandboxing are strictly optional — not part of the core 4-step commit lifecycle `add` → `params create` → `commit` → `push`).
> **Scope:** Local-first `flair_cli` implementation. Cross-repo FlairHub sync and server-side enforcement are follow-up contracts.
> **Decisions:** See [ADR 0014](./adr/0014-immutable-chain-hash-local-signatures-and-signed-sidecars.md), [ADR 0015](./adr/0015-lightweight-zero-docker-evaluator-sandbox.md), [branch-weighted-merge.md](./branch-weighted-merge.md), and [GLOSSARY.md](../GLOSSARY.md).

---

## 1. Guiding Scenarios

1. **The audit drill:** Answer what a model version is, who changed it, on what data fingerprint, who approved it, prove it was not altered, and reproduce its metrics from a single **Audit Pack**.
2. **The contribution gate:** Evaluate a contributor's model update on a held-out dataset you control and record a signed pass/fail decision without seeing their training data.

---

## 2. Data Model (Pre-Beta, No Legacy Fallbacks)

### 2.1 Immutable `commit.json` Additions

Existing fields are reused with **no duplicate aliases** (`previousCommitHash`, `mergedParentHashes`, `paramHash`, `reconstructedParamHash`, `architectureHash`, `classSpaceHash`, `commitType`, `artifactEncoding`, `codec`, `compressionMode`, `deltaEncoding`, `artifactFormatVersion`, `parameterDtype`, `message`, `timestamp`, `metrics`).

New fields written at commit creation (`flair commit`) and never mutated afterward:

- `chainHash` (**required**): SHA-256 over canonical JSON of:
  - `previousCommitChainHash` (`"_GENESIS_COMMIT_"` for genesis), `mergedParentChainHashes` (sorted, or `null`)
  - `paramHash`, `reconstructedParamHash`, `architectureHash`, `classSpaceHash`
  - `commitType`, `artifactEncoding`, `codec`, `compressionMode`, `deltaEncoding`, `artifactFormatVersion`, `parameterDtype`
  - `message`, `timestamp`, `metrics` (always labeled `self-reported`), `provenance` (`null` if absent)
- `localSignature` (optional unless `policy.yaml` sets `require_signature: true`):
  - **Local Commit Signature** using existing Ed25519 **SSH Auth Key** (`algorithm`, `keyFingerprint`, `signature`, `signedAt`) signing `chainHash`.
  - Distinct from push-time `CanonicalCommitPayload` **Commit Attestation** (ADR 0009).
- `provenance` (optional):
  - Training-code commit hash + `dirty` flag, environment record (lockfile/container digest, Python/framework versions), random seed, hyperparameters, and **Dataset Fingerprints** (never raw data).

Missing `chainHash` is a hard verification failure (exit code `1`).

### 2.2 Repository-Level `.flair/` Layout

All post-commit records live outside `commit.json` and bind cryptographically to **`chainHash`** (plus `reconstructedParamHash` for evals), carrying a non-signed `commitHash` lookup pointer updated during **Commit Hash Reconciliation** (`commit_reconciliation.py`):

- `.flair/evals/<name>.json` — immutable registered **Evaluator** metadata (script SHA-256, metric definitions & directions, seed, dataset manifest root hash, declared runtime). Never overwritten; never staged into `commit.json`.
- `.flair/evals/scripts/<name>.py` — verbatim copy of the registered evaluator script.
- `.flair/evals/results/<result-id>.json` — immutable signed **Evaluation Record** sidecars.
- `.flair/reviews/<review-id>.json` — immutable signed **Review Record** sidecars.
- `.flair/tags.json` — named tags bound to `chainHash` (+ non-signed `commitHash` pointer), optional message, timestamp, and optional Ed25519 signature.
- `.flair/keys/` — **public keys only** plus trust and revocation metadata (`revokedAt`, `reason`, `compromised`). Never stores private keys.
- `.flair/policy.yaml` — advisory local governance rules (`require_signature`, `require_eval`, protected branches/tags, self-approval rule, role checks using existing `owner`/`Admin`/`Contributor`).
- `.flair/audit/log` — append-only **hash-chained JSONL** event log (each entry hashes the previous entry) recording pushes, tags, reviews, key trusts/revocations, and policy edits.
- `.flair/.bisect.json` — transient state during `flair bisect` (deleted on `reset`).

### 2.3 Roles & Permissions (No New Roles)

Strictly reuse existing roles from `flair_cli` and `flairhub-backend`:
- **Owner / Admin** (`owner` / `ownerAddress` / `adminIds`): approve/reject reviews, create/move/delete protected tags, trust/revoke keys in `.flair/keys/`, edit `policy.yaml`.
- **Contributor** (and Owner/Admin): commit, run evals, request reviews.
- **No self-approval:** commit author cannot approve their own commit (unless explicitly disabled in `policy.yaml`).

---

## 3. `flair eval`

### 3.1 Concepts & Trust Tiers

- **Evaluator:** Exposes `evaluate(model_path, dataset_path, seed) -> dict[str, float]`. Registered once under `.flair/evals/<name>.json` + `.flair/evals/scripts/<name>.py`. Refuses to overwrite an existing name.
- **Dataset Fingerprint:** Manifest of each file's SHA-256 + root hash. Never copies or uploads data.
- **Metric Trust Tier:**
  - `self-reported`: from `flair metrics set` or `flair-export` (`commit.json` `metrics`).
  - `evaluated-local`: produced by `flair eval`, unsigned or signed by the same key fingerprint as the commit's `localSignature`.
  - `evaluated-independent`: signed by a valid, trusted, unrevoked key fingerprint **different** from the commit signer's key fingerprint (via `flair eval verify --rerun` or a separate evaluator run).

### 3.2 Subcommands

- `flair eval register --name <name> --script <eval.py> --dataset <dir> --metric <k:higher|lower> [--seed N]`
- `flair eval run --commit <ref> --eval <name> [--repeat N] [--tolerance 1e-6] [--timeout SEC] [--compare <ref>] [--min k=v] [--max k=v] [--max-regression k=d] [--allow-dataset-mismatch]`
  1. Resolve commit and reconstruct weights into a **temporary file** (`.pt`/`.npz`) using `torch.load(..., weights_only=True)` for PyTorch (safe load; hard error on unsafe pickle).
  2. Verify `paramHash` and `reconstructedParamHash`. Abort on mismatch.
  3. Recompute dataset fingerprint and compare to registered root hash (abort with exit `3` unless `--allow-dataset-mismatch`, which marks `unverified-dataset`).
  4. Verify evaluator script SHA-256 against `.flair/evals/<name>.json`. Abort on mismatch.
  5. Execute script directly in an **unsandboxed local subprocess** with optional `--timeout` and fixed seed. Print an explicit notice that evaluators run unsandboxed with caller privileges.
  6. If `--repeat > 1`, fail with exit `4` if metrics differ beyond `--tolerance` (default `1e-6`).
  7. Compare against `--compare`, apply gates, write signed **Evaluation Record** sidecar under `.flair/evals/results/<id>.json`.
- `flair eval verify <commit> [--static | --rerun]` — `--static` verifies signature, evaluator hash, and commit `chainHash`/`reconstructedParamHash`; `--rerun` re-executes locally and compares within tolerance (upgrading to `evaluated-independent` when signed by a different trusted key).
- `flair eval list [--commit <ref>]` / `flair eval show <result-id>`

### 3.3 Exit Codes (Command-Specific to `flair eval run`)

Purely offline, distinct from remote HTTP error codes in `errors.py`:

| Code | Meaning |
| --- | --- |
| `0` | Evaluation completed and all gates passed |
| `1` | Gate failed |
| `2` | Evaluator crashed or returned invalid output |
| `3` | Dataset fingerprint mismatch |
| `4` | Nondeterminism beyond tolerance |

### 3.4 Execution Posture (No Sandbox in v1)

Per explicit decision, container/OS sandbox backends are **not** included in v1. Protections in v1 are:
1. `torch.load(..., weights_only=True)` in `flair_cli/cli/utils/param_io.py` (blocks pickle code execution in model weights).
2. Evaluator script SHA-256 check prior to execution.
3. Optional wall-clock `--timeout`.
4. Clear warning in CLI output and plain statement in `limitations.md` that evaluator scripts execute unsandboxed with caller privileges.

---

## 4. `flair audit`

### 4.1 Usage

```bash
flair audit <commit|tag|branch> [--output ./audit-pack] [--format json,html] \
            [--since DATE] [--until DATE] [--reproduce] \
            [--framework generic|eu-ai-act|rbi] [--redact]
```

- **Formats in v1:** `json` and `html` only (no PDF library dependency; users can print HTML to PDF).
- **Determinism:** Exclude volatile exporter paths and timestamps from canonical pack files so `manifest.json` SHA-256 hashes match identically across clones of the same commit. Store `exportedAt` and the exporter's Ed25519 signature solely in `manifest.sig`.
- **Redaction (`--redact`):** Strips human-readable names, commit messages, review messages, and notes while preserving hashes, key fingerprints, timestamps, metrics, and trust tiers. Clearly notes that recomputing `chainHash`/signatures over stripped text requires the unredacted source.
- **Framework flag (`--framework`):** Reorders HTML sections as a checklist helper only — not a compliance certification.

### 4.2 Pack Contents

- `summary.html` (pass/fail/warning per check with reasons)
- `lineage.json`, `provenance.json`, `evals.json`, `reviews.json`, `changes.json` (reusing `flair diff --json`)
- `manifest.json` (SHA-256 of every canonical file) and `manifest.sig` (`exportedAt` + exporter signature)
- `limitations.md` (always included; states plainly what the pack does **not** prove: data quality, proof of training, truth of `self-reported` metrics, signer honesty, unsandboxed evaluator execution, and advisory-only nature of local policy/trust files until FlairHub enforces them remotely)

### 4.3 Subcommands & Exit Codes

- `flair audit log [--since DATE] [--until DATE]` — exports the hash-chained `.flair/audit/log` and verifies its chain.
- `flair audit diff <tagA> <tagB>` — release change summary using `flair diff --json`, eval deltas, and reviews.
- `flair audit inventory [--root <dir>]` — scans local subdirectories containing `.flair/` (defaults to cwd) and reports owner, latest protected/production tag, last eval date/tier, and review status.

Exit codes: `0` all checks passed, `1` verification failure (tamper, missing `chainHash`, hash mismatch, bad/revoked signature), `2` passed with warnings (e.g., only `self-reported` metrics or unsigned commits when policy does not require signatures).

---

## 5. Supporting Commands

- **`flair verify [<ref>|--all] [--remote]`:** Verifies `chainHash` chain (hard-failing on missing `chainHash`), `localSignature` against `.flair/keys/`, `paramHash` + `reconstructedParamHash` by reconstruction, and `architectureHash` continuity. Prints first failing commit and reason. Exit `0` / `1`.
- **`flair keys`:** `list`, `export`, `trust <file>`, `revoke <key-id> [--reason ...] [--compromised]`. Reuses existing SSH Auth Keys (no duplicate keygen/private keys in repo). Normal revocation flags signatures with `signedAt >= revokedAt`; `--compromised` flags *all* signatures from that key.
- **`flair review`:** `request <ref>`, `approve|reject <ref> -m 'reason' [--eval <result-id>]`, `list`. Writes signed **Review Record** sidecars bound to `chainHash`; enforces existing `owner`/`Admin` approval rules and no self-approval.
- **`flair tag`:** `flair tag <name> [<commit>] [-m msg] [--sign]`, `--list`, `-d`. Stores in `.flair/tags.json` bound to `chainHash`, logs all mutations to `.flair/audit/log`, gates protected tag moves/deletes via `policy.yaml`.
- **`flair branch <name> [<commit>]`:** Extend existing `flair branch` to optionally start from any local commit hash or tag.
- **`flair bisect`:** `start --good <commit> --bad <commit>`, `run --eval <name> [--min/--max ...]`, `good|bad`, `reset`. Non-destructive: stores state in `.flair/.bisect.json` and reconstructs midpoint weights in temp files without moving branch tips or creating commits.
- **`flair merge branch <branch> [--weights ...] [--dry-run]`:** Deferred behind existing `flair merge create`/`list`; full design and drawbacks documented in [branch-weighted-merge.md](./branch-weighted-merge.md).
- **`flair data fingerprint <dir> [--out manifest.json]`** and **`flair env capture`**: Stage optional provenance artifacts picked up automatically by `flair commit`.

---

## 6. Changes to Existing Commands

- `flair_cli/cli/utils/param_io.py`: Switch `torch.load` to `weights_only=True` by default with clear error on unsafe pickle artifacts. (`safetensors` deferred.)
- `flair commit`: Compute `chainHash`, include staged `provenance` if present, sign `localSignature` automatically when an SSH Auth Key is available (warn if absent; fail closed if `policy.yaml` sets `require_signature: true`). Keep ZKP optional (ADR 0010).
- `flair metrics set`: Keep as-is; display/label metrics as `self-reported`.
- `flair push`: Run `flair verify` first and enforce local `policy.yaml` checks (signatures, required evals, protected tags). Reconcile non-signed `commitHash` pointers in eval/review sidecars and `.flair/tags.json`.
- `flair clone` / `flair checkout`: Verify `chainHash` and parameter hashes; fail loudly on mismatch.
- `flair log`: Show badges for `signed`, `evaluated-local`, `evaluated-independent`, and `approved`.
- `flair status`: Show whether the latest/staged commit has a `localSignature` and `Evaluation Record`.
- `flair branch`: Add optional `<commit>` starting point.
- `flair diff`: Ensure `--json` output serves as the single source of truth reused by `flair audit`.

---

## 7. Build Order & Later-Phase Placeholders

1. `chainHash`, `localSignature`, `flair keys`, `flair verify`, and `torch.load(..., weights_only=True)`.
2. `flair eval register`, `eval run` (unsandboxed, temp model file, `0/1/2/3/4` exit codes), `eval verify`, `eval list`, `eval show`.
3. `flair audit` (`json,html` deterministic packs, `limitations.md`, `log`, `diff`, local `inventory`). Run the audit drill with someone unfamiliar with Flair before proceeding.
4. `flair review`, `flair tag`, `.flair/policy.yaml`, hash-chained `.flair/audit/log`, and `flair push` verification gates.
5. `flair branch <name> <commit>`, `flair bisect`, and (optional) `flair merge branch`.
6. **Later phases (not yet detailed):** `flair bundle`, `flair prune`, `flair doctor`, `flair import`, `flair usage`, and cross-repo FlairHub sync/server-side enforcement.
