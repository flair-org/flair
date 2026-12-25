# ADR 0014: Immutable `chainHash`, Local SSH Commit Signatures, and Reconciliation-Safe Sidecars

## Status
Accepted (reconciled with ADR 0003, ADR 0004, ADR 0009, ADR 0011, and ADR 0013)

## Context
Adding verifiable evaluation (`flair eval`), governance (`flair review`, `flair tag`, `flair keys`), and reproducible audit packs (`flair audit`) requires tamper-evident history and post-commit attestations. However, three invariants of the existing `flair_cli` architecture make a naive inline design impossible:

1. Local commits carry temporary UUID v4 `commitHash` identifiers until `flair push` reconciles them to FlairHub's SHA-256 **Authoritative Commit Hash** (ADR 0003).
2. Existing push-time Ed25519 signing signs `CanonicalCommitPayload`, which binds `sessionJti` and `paramsIpfsId` — values that do not exist offline (ADR 0009).
3. Independent evaluations (`evaluated-independent`) and reviews occur *after* a commit is finalized; appending them inside `commit.json` would mutate a signed commit and break its hash chain.

Because Flair is pre-beta, no historical legacy commits need backward-compatibility fallbacks (consistent with ADR 0011).

## Decisions

1. **Separate `chainHash` from `commitHash` (No Legacy Fallback)**:
   - `commitHash` keeps ADR 0003's UUID v4 → server-assigned SHA-256 lifecycle.
   - Every finalized `commit.json` MUST contain a deterministic `chainHash` computed over canonical JSON of its immutable birth-time fields: `previousCommitChainHash`, `mergedParentChainHashes`, `paramHash`, `reconstructedParamHash`, `architectureHash`, `classSpaceHash`, `commitType`, `artifactEncoding`, `codec`, `compressionMode`, `deltaEncoding`, `artifactFormatVersion`, `parameterDtype`, `message`, `timestamp`, `metrics`, and `provenance` (`null` when absent).
   - Missing `chainHash` is a hard verification failure (exit code `1`), matching ADR 0011's no-legacy policy.

2. **Reuse Existing SSH Auth Keys with a Separate Offline `localSignature` Envelope**:
   - Do not introduce a separate repo-local keypair generator or store private keys under `.flair/`.
   - Reuse `flair_cli`'s Ed25519 **SSH Auth Key** loading (`ssh-agent` / `~/.ssh/id_ed25519_flair`). Store only public keys, trust status, and revocation metadata (`revokedAt`, `reason`, `compromised`) under `.flair/keys/`.
   - `flair commit` attaches a **Local Commit Signature** (`localSignature`) over `chainHash` whenever an SSH Auth Key is available; otherwise it warns and creates an unsigned commit unless `.flair/policy.yaml` sets `require_signature: true`.
   - Push-time `CanonicalCommitPayload` attestation (ADR 0009) remains unchanged until the FlairHub backend contract evolves.

3. **Keep `commit.json` Strictly Immutable; Bind Sidecars to `chainHash`**:
   - Post-commit **Evaluation Records** (`.flair/evals/results/<id>.json`), **Review Records** (`.flair/reviews/<id>.json`), and tags (`.flair/tags.json`) are stored as separate immutable/logged records outside `commit.json`.
   - Sidecars sign `chainHash` (plus `reconstructedParamHash` for evaluations) rather than `commitHash`, keeping a non-signed `commitHash` lookup pointer that `commit_reconciliation.py` updates during `flair push`. Thus offline evaluations, reviews, and tags stay cryptographically valid across push reconciliation without re-signing.

4. **Reuse Existing Repository Roles and Enforce Safe Tensor Loading**:
   - Governance checks reuse existing Flair roles (`owner` / `Admin` / `Contributor`) with no additional role taxonomy (`developer`, `validator`, `approver`).
   - `param_io.py` switches to `torch.load(..., weights_only=True)` by default to eliminate arbitrary pickle execution on load; `safetensors` migration is deferred.

5. **Unsandboxed Local Evaluators and Deterministic `json,html` Audit Packs**:
   - Evaluator sandboxing/container machinery is explicitly omitted in v1. `flair eval` verifies evaluator script SHA-256 hashes and enforces optional wall-clock timeouts, documenting plainly in CLI output and `limitations.md` that evaluator scripts execute unsandboxed with caller privileges.
   - `flair audit` v1 emits deterministic `json` and `html` packs only (no PDF dependency). Volatile exporter metadata (`exportedAt`, exporter signature) lives exclusively in `manifest.sig` so canonical `manifest.json` hashes match across clones of the same commit.

## Considered Options
- **Mutating `commit.json` with inline `evals[]` and `reviews[]`**: Rejected because post-commit mutations invalidate birth-time signatures and hash chains.
- **Replacing local UUID `commitHash` with client-computed SHA-256**: Rejected because it breaks ADR 0003 reconciliation assumptions and FlairHub's authoritative hash contract.
- **Adding a container/OS sandbox backend for `flair eval`**: Rejected by explicit scope decision to avoid heavy cross-platform runtime complexity (Docker/bwrap/Windows Job Objects) in v1.
- **Introducing `developer` / `validator` / `approver` roles**: Rejected to stay aligned with the existing `owner` / `Admin` / `Contributor` model across `flair_cli` and `flairhub-backend`.

## Consequences
- Every local commit, evaluation, review, and tag forms a verifiable, offline-first integrity chain that survives `flair push` UUID-to-SHA-256 reconciliation intact.
- Cross-repo FlairHub sync and server-side enforcement of evals, reviews, tags, policy, and audit logs remain a clean follow-up protocol rather than a blocker for `flair_cli`.
- Local `.flair/policy.yaml` and `.flair/keys/` remain advisory on a user's own machine until FlairHub enforces them remotely; `.flair/audit/log` provides hash-chained tamper detection, not server authority.
- Existing `flair eval` users must inspect third-party evaluator scripts before running them, and `limitations.md` states both unsandboxed execution and local-only policy limits plainly.
