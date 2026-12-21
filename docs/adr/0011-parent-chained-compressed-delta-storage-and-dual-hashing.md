# ADR 0011: Parent-Chained Losslessly Compressed Delta Storage and Dual-Hash Signing

## Status
Accepted

## Context
Although `flair commit` wrote parameter diffs to `.delta_params/delta.pt` / `delta.npz` and recorded `deltaParams` in `commit.json`, three gaps defeated Flair's core storage model:

1. **Wrong artifact uploaded**: `flair push` and `flair seqpush` both read `c_data["params"]["file"]` rather than `deltaParams`, uploading full parameters even for `DELTA` commits.
2. **No compression**: Serialization used uncompressed `torch.save` and `np.savez`. Subtracting two dense `float32` tensors yields a dense `float32` tensor of the exact same byte size, contradicting the README's `~90-95% smaller` claim.
3. **Broken lifecycle & reconstruction**: `flair params create` and `flair commit` both duplicated delta computation; `_cleanup_old_full_params()` deleted `params.pt` from older offline `DELTA` commits while `_is_commit_complete()` required `params.pt` to exist; `_garbage_collect_local_commits()` evicted by `mtime` without respecting reconstruction ancestors; `commit_reconciliation.py` did not rewrite `deltaParams.previousCommitHash`; and `flair clone` downloaded only the latest commit's `params.ipfsObject` without reconstructing from a checkpoint chain.

Because Flair is **pre-launch** with no historical signatures or repositories requiring migration, we can establish a single clean contract across `flair_cli` and FlairHub without dual-version compatibility shims.

## Decisions

### 1. Hybrid Parent-Chained Delta Storage (Delta-Only Remotely)
- **Delta base reference**: Canonical deltas are **parent-chained** (`Δ_t = W_t - W_{t-1}`), not checkpoint-direct (`W_t - W_0`). Consecutive training updates generally have smaller magnitude and better compressibility than accumulated drift from an older checkpoint.
- **Periodic full checkpoints**: Bound reconstruction cost and blast radius by automatically promoting a commit to `CHECKPOINT` when **either** trigger fires:
  - `maxDeltaChainLength = 10` (promote after 10 consecutive `DELTA` commits), or
  - `deltaSizeRatioThreshold = 0.80` (promote if compressed delta bytes ≥ 80% of compressed full-checkpoint bytes).
  Both thresholds are configurable in `config.yaml`, and users can force a snapshot with `flair commit --checkpoint`.
- **Delta-only remote storage**: For `DELTA` commits, FlairHub stores **only** the compressed delta binary in `StorageObject` (no duplicate full-parameter snapshot remotely). `CHECKPOINT` commits store compressed full parameters.

### 2. Lossless Compression by Default & Versioned Codec Envelope
- **Default policy**: Lossless compression only, preserving original tensor dtype and exact stored delta bytes.
  - **Preferred codec**: `zstd` (add `zstandard` as a dependency in `pyproject.toml`).
  - **Compatibility fallback**: `deflate` (`zlib`).
- **v1 scope**: Compress serialized dense tensor payloads (`params.pt` / `params.npz` or `delta.pt` / `delta.npz`) with explicit versioned metadata:
  - `artifactFormatVersion`: `1`
  - `codec`: `"zstd" | "deflate"`
  - `compressionMode`: `"lossless"`
  - `deltaEncoding`: `"dense"`
  - `artifactEncoding`: `"FULL_PARAMETERS" | "DELTA"`
  - `parameterDtype`: explicit dtype label (e.g., `"float32"`)
  - `originalSize`, `compressedSize`, `reconstructionExact`: `true`
- **Deferred work**: Zero-aware sparse lossless encoding is deferred to v2 after real-model benchmarks. Any future **lossy** codecs (quantization, pruning, low-rank) must be explicitly opt-in, mark commits as approximate, and never be silently treated as exact checkpoints or exact parent deltas.

### 3. Explicit `ArtifactEncoding` (No Legacy Backfill / No `UNKNOWN`)
Keep `commitType` (`CHECKPOINT` | `DELTA`) distinct from `artifactEncoding`:
- `FULL_PARAMETERS` (used by `CHECKPOINT` commits)
- `DELTA` (used by `DELTA` commits)

Because Flair is pre-launch, `artifactEncoding` is mandatory on every commit. There is no `UNKNOWN` value, no backfill job, and no legacy full-params fallback; `flair clone` validates `artifactEncoding` and rejects missing or unsupported metadata.

### 4. Dual-Hash Integrity & Single Signed `CanonicalCommitPayload`
Separate wire-artifact integrity from reconstructed model-state integrity:

| Field | What It Identifies | Who Verifies | Signed? |
|---|---|---|---|
| `paramHash` | SHA-256 of the exact uploaded compressed wire bytes | FlairHub server (and CLI on download) | Yes |
| `reconstructedParamHash` | SHA-256 of `CanonicalTensorStreamV1` over the uncompressed full weights | Flair CLI (after decompression/replay) | Yes |
| `codec` | Compression algorithm (`zstd` \| `deflate`) | Client decoder | Yes |
| `compressionMode` | `lossless` (future: `lossy`) | Client decoder | Yes |
| `deltaEncoding` | `dense` (future: `sparse` / etc.) | Client decoder | Yes |
| `artifactEncoding` | `FULL_PARAMETERS` \| `DELTA` | Client & server | Yes |
| `artifactFormatVersion` | Container/format version (`1`) | Client decoder | Yes |
| `parameterDtype` | Tensor dtype representation | Client decoder | Yes |

- FlairHub hashes the **exact received bytes** without decompressing or deserializing PyTorch/NumPy tensors.
- `reconstructedParamHash` is stored and signed as an authenticated provenance claim; FlairHub does not independently validate it.
- Because Flair is pre-launch with no historical signatures, extend the single `CanonicalCommitPayload` directly—do **not** introduce a `payloadVersion` v1/v2 split.
- Planned FlairHub `Commit` schema additions (cross-repo): `reconstructedParamHash`, `codec`, `compressionMode`, `deltaEncoding`, `artifactEncoding`, `artifactFormatVersion`, `parameterDtype`.

### 5. Frozen `CanonicalTensorStreamV1` Specification (`reconstructedParamHash`)
`reconstructedParamHash = SHA256(CanonicalTensorStreamV1)`:

1. **Stream header**:
   - Magic bytes: `FLAIR-TENSOR-HASH` (fixed ASCII byte sequence)
   - `formatVersion`: `uint32` LE (`1`)
   - `tensorCount`: `uint32` LE
2. **Tensor ordering**:
   - Valid UTF-8 tensor names only; reject duplicates; no silent Unicode normalization, no locale or case folding.
   - Sort by unsigned byte-wise lexicographical order of UTF-8 name bytes.
3. **Per-tensor encoding**:
   - `name_length`: `uint32` LE
   - `name`: UTF-8 bytes
   - `dtype_tag`: fixed, versioned numeric enum (never raw framework strings)
   - `rank`: `uint32` LE
   - `shape`: `uint64[]` LE
   - `data_length`: `uint64` LE
   - `data`: row-major (C-contiguous) little-endian canonical bytes
4. **Supported dtypes (v1)**: `float16`, `float32`, `float64`, `int8`, `int16`, `int32`, `int64`, `uint8`, `uint16`, `uint32`, `uint64`, `bool`. Unsupported dtypes fail explicitly.
5. **Normalization rules**:
   - IEEE-754 `-0.0` normalized to `+0.0`.
   - All NaN bit patterns normalized to one canonical quiet NaN per floating-point dtype (`float16`, `float32`, `float64` specified separately).
   - Preserve `±Inf` and all other finite values exactly; no rounding, quantization, or casting.
6. **Hash scope**: Only tensor names, dtypes, shapes, and canonical values. Exclude framework metadata, device placement, optimizer state, timestamps, and architecture metadata.
7. **Versioning & verification**: Once released, v1 semantics never change (future changes require `formatVersion: 2`). Cross-framework test vectors (PyTorch + TensorFlow) covering insertion order, non-contiguous/transposed views, `-0.0`, multiple NaN bit patterns, empty/scalar tensors, endianness, unsupported dtypes, and duplicate names are required before considering v1 complete.

### 6. CLI Lifecycle, Push, Reconciliation, and Clone Invariants
- **Single delta computation path**: `flair commit -m` is the sole place that computes deltas, compresses artifacts, computes both hashes, and decides `CHECKPOINT` promotion. Remove duplicate delta computation from `flair params create`.
- **Upload artifact selection**: Both `flair push` and `flair seqpush` upload `deltaParams` for `DELTA` commits and `params` for `CHECKPOINT` commits, sending codec/encoding/dual-hash metadata in manifest and finalize payloads.
- **Offline completeness & cleanup**:
  - `_is_commit_complete()` validates the actual upload artifact (`deltaParams` file for `DELTA`, `params` file for `CHECKPOINT`).
  - `_cleanup_old_full_params()` removes local `params.pt` only after verifying the compressed delta file exists and matches its hash.
- **Reconciliation**: `commit_reconciliation.py` rewrites `deltaParams.previousCommitHash` to the authoritative SHA-256 alongside `previousCommitHash` and `mergedParentHashes`.
- **Clone reconstruction**: `flair clone` traverses ancestry to the nearest `CHECKPOINT`, downloads the checkpoint and ordered `DELTA` chain, verifies every `paramHash`, decompresses and replays chronologically, verifies `reconstructedParamHash` at **every intermediate commit where present** as well as the final state, and updates the working model atomically (no partial state on failure).
- **Pull scope**: `flair pull` remains metadata/status-only and never silently modifies local model weights (`flair pull --reconstruct` is deferred future scope).

### 7. Dependency-Aware Retention & Local Soft Nudge
- **Remote and local invariant**: Neither FlairHub garbage collection nor `_garbage_collect_local_commits()` may delete a `CHECKPOINT` or intermediate `DELTA` required to reconstruct any retained descendant commit, nor may local GC delete unpushed commits.
- **Local threshold nudge**: When local commits reach `commitRetentionLimit` (default `25`), print a non-blocking notice suggesting the user push to FlairHub to stay safe and save local disk space.

## Considered Options
- **Checkpoint-direct deltas (`W_t - W_0`)**: Rejected because accumulated drift produces larger, less compressible deltas than consecutive updates; periodic checkpoints already cap reconstruction length while keeping ordinary deltas small. Note that checkpoint-direct deltas also do not eliminate floating-point/lossy error—they only avoid multi-step accumulation.
- **Lossy compression by default (quantization / pruning)**: Rejected because model provenance and exact reproducibility demand lossless default storage.
- **Dual storage (full params + delta) on FlairHub**: Rejected because it forfeits the storage and bandwidth objective of Delta Commits.
- **Legacy `UNKNOWN` encoding backfill & `payloadVersion: 2` signing split**: Rejected because Flair is pre-launch with no historical data or signatures to preserve.

## Consequences
- **Positive**: Actual delta storage and bandwidth savings, verified wire and reconstructed integrity, framework-independent canonical hashing, deterministic atomic clone reconstruction, and a clean single code path in `flair commit`.
- **Positive**: FlairHub remains tensor-framework agnostic—it verifies received bytes against signed `paramHash` without deserializing models.
- **Trade-off**: `flair clone` must fetch and replay up to `maxDeltaChainLength` artifacts instead of one file, mitigated by periodic/ratio-based checkpoint promotion.
- **Cross-repo coordination**: FlairHub must implement the updated `Commit` schema fields, `ArtifactEncoding` enum, updated `CanonicalCommitPayload` verification, checkpoint-chain fetch support for `clone`, and dependency-aware remote GC.
- **Docs alignment**: `README.md` claims regarding delta compression ratios must be revised to reflect measured lossless benchmarks rather than an unverified `~90-95%` figure.
