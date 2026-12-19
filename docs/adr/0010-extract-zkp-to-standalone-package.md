# ADR 0010: Extract ZKP into Standalone `flair-zkp` Package and Make Backend ZKP Optional

## Status
Accepted

## Context
Flair previously treated EZKL-based **Zero-Knowledge Proof (ZKP)** generation as a mandatory step in the core commit lifecycle (`add` -> `params create` -> `zkp create` -> `commit` -> `push`). In the default Flair workflow, however, model weights are already pushed to the repository—where SHA-256 `paramHash`, hash-chained history, and **Commit Attestation** provide integrity and authorship at near-zero cost. Requiring EZKL proofs on every commit introduced heavy friction (minutes per commit, SRS downloads, Python 3.9–3.11 constraint, small/medium quantized circuit limits), did not bind the proof to `paramHash`, and created a direct conflict between `flair revert` (which copies parent proof files) and `seqpush`'s `commit/create/zkml-check` uniqueness check (409 conflict).

## Decisions

1. **Extract All ZKP and EZKL Functionality to a Separate Repository (`flair-zkp`)**:
   - `flair-zkp` is a completely decoupled, standalone Python package in its own separate Git repository with its own `pyproject.toml` and `ezkl>=0.4.0` dependency (Python 3.9–3.11).
   - It necessarily includes:
     - All `flair zkp` commands (`create`, `verify`, `status`) from `flair_cli/cli/zkp.py` and `flair_cli/cli/zkp_utils.py`.
     - The EZKL/SNARK evaluation proof commands (`metrics evaluate` and `metrics verify`) from `flair_cli/cli/metrics.py` (`ezkl.get_srs`, `ezkl.poseidon_hash`, `proofs.zlib`, `proof.zlib`, `verification_key.zlib`, `settings.zlib`).
     - Related ZKP tests (e.g., `tests/test_metrics_zkp.py`).
   - Existing proof formats and circuit behavior are preserved as-is during extraction; `flair-zkp`'s README must explicitly document that the proof attests to quantized inference/evaluation only and does **not** currently bind `paramHash`, prove training data provenance, prove training execution, or establish contributor identity.

2. **Remove All ZKP Commands, State, and Requirements from `flair_cli`**:
   - Core commit flow becomes the **4-Step Commit Lifecycle**: `add` -> `params create` -> `commit` -> `push`.
   - Remove `flair zkp` command mounting (`flair_cli/main.py`), `zkp.py`, `zkp_utils.py`, and `ezkl>=0.4.0` (plus the `crypto` pytest marker) from `pyproject.toml`. Leave `torch`, `tensorflow`, `onnx`, `tf2onnx`, and `numpy` untouched in this change.
   - Keep `flair metrics` in `flair_cli` strictly as plain, EZKL-free metric tracking (`set`, `import`, `show`, `reset`).
   - Remove all ZKP completeness gates, `"zkp"` fields, `zkml-check`, `zkml-upload`, and `zkmlReceiptToken` requirements from `add.py`, `commit.py`, `local_commits.py`, `status.py`, `push.py`, `seqpush.py`, `merge.py`, `direct_upload.py`, and `errors.py`.
   - Stop creating `.flair/.zkp` / `.flair/.prev_zkp` (`init.py`, `remote.py`), stop copying parent ZKP files in `revert.py`, and stop auto-downloading `ZKMLProof` artifacts in `clone.py` and `branch.py`.
   - Update README and CLI messages to remove claims that ZKP is required for commits.

3. **Make ZKP Strictly Optional in `flairhub-backend` (External Repo Contract)**:
   - `push/manifest`, `push/finalize`, and `commit/create/finalize` must succeed without `zkp`, `needsZkp`, `zkmlToken`, or `zkmlReceiptToken`.
   - Expose a standalone optional post-commit proof upload/attachment flow keyed by `(repo_hash, branch_hash, commit_hash)` for `flair-zkp` to call.
   - Keep existing `ZKMLProof` schema fields nullable/optional and readable for full backward compatibility (no destructive schema drops or migrations).

4. **Frontend / Messaging Alignment (External Repo)**:
   - Remove ZKP requirements, missing-proof warnings, and "ZKML-first" messaging from core docs and UI.
   - Keep optional, conditional display of proof status/details only when a commit actually has proof data attached.

5. **Out of Scope**:
   - Provenance alternatives (signed commits, hash-chained history, dataset fingerprints, environment records, reproducible evaluation harness) are tracked separately as future work.
   - Cryptographic binding of EZKL proofs to `paramHash` is deferred until after `flair-zkp` is extracted.

## Considered Options
- **In-monorepo `flair-zkp/` subpackage**: Rejected in favor of a fully separate Git repository and standalone package to guarantee zero dependency or release coupling with `flair_cli`.
- **Keep `metrics evaluate` / `metrics verify` in `flair_cli`**: Rejected because both rely directly on EZKL (`ezkl.get_srs`, `ezkl.poseidon_hash`, SNARK bundles), preventing removal of `ezkl>=0.4.0` from `flair_cli`.
- **Drop existing `ZKMLProof` data from backend**: Rejected to preserve backward compatibility for historical commits that already carry proofs.

## Consequences
- `flair_cli` drops `ezkl>=0.4.0` and all commit-blocking ZKP friction; every commit completes cleanly via the 4-step lifecycle.
- The `revert` vs. `seqpush` `zkml-check` uniqueness conflict is eliminated by construction in `flair_cli`.
- Users who need private-weight inference or evaluation attestation install and run `flair-zkp` independently and attach proofs post-commit.
- `flairhub-backend` and the frontend must implement the paired optional-ZKP contract in their respective repositories.
