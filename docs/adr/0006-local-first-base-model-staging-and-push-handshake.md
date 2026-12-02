# ADR 0006: Local-First Base Model Staging and Push Manifest Handshake Integration

## Status
Accepted

## Context
Following [ADR 0003](0003-push-manifest-handshake-and-local-first-lifecycle.md), repository initialization (`flair init`), branching (`flair branch`), and commit construction (`add`, `params create`, `zkp create`, `commit`) run 100% offline, deferring all remote mutations to `flair push`. However, `flair basemodel add` still contacted `POST /api/repo/hash/:repoHash/basemodel/upload` directly, creating three architectural problems:

1. **Broken Local-First Model**: Running `flair basemodel add` failed offline or before linking a remote repository.
2. **Orphaned / Unsynchronized State**: Uploading a base model independently of the first commit allowed repositories to contain a persisted base model without a genesis commit—or allowed genesis commits to be pushed without a base model.
3. **Lack of First-Commit Invariant**: Because every model commit in Flair is derived from the repository's founding Base Model, the Base Model must be uploaded **mandatorily with the first commit** of an empty repository, **only by a repository Admin (owner or admin)**, and **never** on subsequent commits or branches once any commit exists.

---

## Decisions

### 1. Offline Repository-Level Staging (`.flair/.basemodel/` & `.flair/basemodel.json`)
- `flair basemodel add <file>` (and its alias `flair basemodel upload <file>`) executes **100% offline** with zero backend requests.
- The file is copied into `.flair/.basemodel/<fileName>`, and a dedicated manifest `.flair/basemodel.json` records:
  ```json
  {
    "fileName": "model.pt",
    "fileExtension": ".pt",
    "stagedFile": "model.pt",
    "sha256": "64-char-hex-digest",
    "size": 10485760,
    "status": "STAGED",
    "stagedAt": "2026-12-02T18:00:00Z",
    "pushedAt": null,
    "cid": null,
    "url": null
  }
  ```
- Keeping base model staging metadata in `.flair/basemodel.json` (separate from `.flair/repo.json`) ensures `flair remote add origin <repo_hash>` preserves locally staged base models when overwriting `repo.json` with remote metadata.
- **Flexible Staging Order**: Users may stage the Base Model before or after creating local commits prior to the first push (`flair init` also prompts to stage a detected base model file locally). During a genesis `flair commit`, if no base model is staged (and no remote `baseModelHash` is known), the CLI prints a reminder that the first commit mandatorily requires a base model before pushing.
- **Offline Pre-Checks**: `flair basemodel add` validates:
  1. File exists and has an extension in `ALLOWED_BASE_MODEL_EXTENSIONS`.
  2. No base model is already finalized (`status != "PUSHED"` and no remote `baseModelHash` recorded in `repo.json`).
  3. No commits have already been pushed (`REMOTE_HEAD` does not exist).
  4. If remote `ownerAddress` / `adminIds` are already cached in `repo.json` (e.g., after `flair remote add` or `flair clone`), verifies the current authenticated principal is Owner or Admin (exit code `2`).
- **Pre-Push Mutability vs. Post-Push Immutability**:
  - While `status == "STAGED"`, running `flair basemodel add <new_file> --force` replaces the staged file, and `flair basemodel delete` unstages/deletes it offline.
  - Once `status == "PUSHED"` (or recorded remotely), the Base Model is strictly **immutable**; `flair basemodel add` rejects modifications with exit code `1`.

### 2. Mandatory First-Commit Invariant & Multi-Commit Genesis Push
- **Empty Repository Requirement**: Pushing to an empty remote repository (0 commits across all branches on the backend, and the push batch begins at `_GENESIS_COMMIT_`) **mandatorily requires** a Base Model unless the remote repository already has `baseModelHash` set.
- **Multi-Commit First Push**: An Admin may create multiple commits offline (Commit 1 with `previousCommitHash == "_GENESIS_COMMIT_"`, followed by Commit 2, etc.) and push them together in the repository's first push batch along with the staged Base Model.
- **Permanent Window Closure**: Once the remote repository contains ≥ 1 commit on *any* branch (or already has a `baseModelHash`), **no subsequent commit or branch push may include a Base Model**.
- **Enforced in Two Places**:
  1. **CLI Pre-Flight (`flair push`)**: Checks whether the push starts at `_GENESIS_COMMIT_` on an empty remote repository (`remoteHeadCommitHash == null` and no remote `baseModelHash` known). If no staged base model exists, `flair push` fails fast before network upload and instructs the user to run `flair basemodel add <weights_file>`.
  2. **Authoritative Backend Gate (`POST /push/manifest`)**: Enforces Owner/Admin RBAC (`403`), mandatory presence on empty repo (`400`), and non-empty / already-exists immutability (`409`).

### 3. Atomic Tokenized Push Manifest Handshake Extension

The 4-phase Push Manifest Handshake from [ADR 0003](0003-push-manifest-handshake-and-local-first-lifecycle.md) is extended as follows:

```
    CLI                                                      FlairHub Backend
     |                                                          |
     | --- 1. POST /api/repo/hash/{repoHash}/push/manifest ---> |
     |     (includes optional baseModel: {fileName, ext,        | (Validates RBAC [Owner/Admin],
     |      sha256, size})                                      |  empty-repo & genesis rules,
     |                                                          |  mandatory baseModel on empty repo,
     |                                                          |  checks retry cache by sha256)
     | <-- 2. 200 OK (missingCommits + baseModel token) ------- |
     |     (or 400 / 403 / 409 fail-fast before any upload!)    |
     |                                                          |
     | [If baseModel.needsUpload == true]                       |
     | --- 3a. POST /api/repo/hash/{repoHash}/push/basemodel-upload ->
     |     (multipart: baseModel + pushSessionId +              | (Uploads to IPFS/storage,
     |      baseModelUploadToken)                               |  caches receipt in PushSession;
     | <-- 200 OK { baseModelReceiptToken, cid, url, ext } ---- |  does NOT mutate Repo yet)
     |                                                          |
     | [Loop through missingCommits serially]                   |
     | --- 3b. POST .../commit/create/zkml-upload ------------> |
     | --- 3c. POST .../commit/create/params-upload ----------> |
     |                                                          |
     | --- 4. POST /api/repo/hash/{repoHash}/push/finalize ---> |
     |     (pushSessionId, commits: [...],                      | (Atomic transaction: persists
     |      baseModelReceiptToken?)                             |  Repository.baseModelHash +
     |                                                          |  genesis commit(s) + branch HEAD)
     | <-- 200 OK { branchHead, commitHashMap, baseModel? } --- |
     |                                                          |
  [Mark .flair/basemodel.json PUSHED, delete .flair/.basemodel/ copy,
   apply journaled commit hash reconciliation]
```

#### Phase 1: `POST /api/repo/hash/:repoHash/push/manifest`

**Request Addition (`baseModel` optional object):**
```json
{
  "clientVersion": "1.0.0",
  "repoHash": "remote-repo-hash",
  "targetBranch": {
    "name": "main",
    "branchHash": "uuid-v4-branch-hash",
    "parentBranchHash": null,
    "description": "Push to main"
  },
  "remoteHeadCommitHash": null,
  "baseModel": {
    "fileName": "model.pt",
    "fileExtension": ".pt",
    "sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
    "size": 10485760
  },
  "commits": [ ... ]
}
```

**Backend Validation Matrix in `/push/manifest`:**
| Condition | HTTP Status | Error Code / Message |
| :--- | :--- | :--- |
| Repo has 0 commits across all branches AND `repo.baseModelHash == null` AND request omits `baseModel` | `400 Bad Request` | `BASE_MODEL_REQUIRED`: "The first commit of a repository must include a base model." |
| Request includes `baseModel` AND caller is neither `repo.ownerAddress` nor in `repo.adminIds` | `403 Forbidden` | `BASE_MODEL_FORBIDDEN`: "Only the repository owner or an admin can upload the base model." |
| Request includes `baseModel` AND `repo.baseModelHash != null` | `409 Conflict` | `BASE_MODEL_IMMUTABLE`: "Base model already exists and cannot be overwritten." |
| Request includes `baseModel` AND repo already has ≥ 1 non-deleted commit across any branch (or first commit in manifest does not start at `_GENESIS_COMMIT_`) | `409 Conflict` | `BASE_MODEL_ONLY_ON_FIRST_COMMIT`: "Base model can only be uploaded with the first commit in an empty repository." |
| Request includes `baseModel` AND invalid `fileExtension` | `400 Bad Request` | `INVALID_BASE_MODEL_EXTENSION` |

> [!IMPORTANT]
> The CLI MUST NOT fall back to `flair seqpush` on `400`, `403`, or `409` responses from `POST /push/manifest`. Fallback to `seqpush` is permitted only on `404` / `405` / `501` (endpoint unimplemented) **and** only when no staged base model is pending.

**Response Addition (`baseModel` optional object):**
```json
{
  "data": {
    "pushSessionId": "uuid-v4-push-session",
    "status": "NEGOTIATED",
    "branchHash": "uuid-v4-branch-hash",
    "branchId": "branch-id",
    "upToDate": false,
    "existingCommitHashMap": {},
    "baseModel": {
      "needsUpload": true,
      "uploadToken": "jwt-base-model-upload-token",
      "receiptToken": null,
      "cid": null,
      "fileExtension": ".pt",
      "url": null
    },
    "missingCommits": [ ... ]
  }
}
```
- **Retry-Resume Support**: If a prior push uploaded the same base model (`sha256` match) and crashed before `/push/finalize`, the backend returns `needsUpload: false` along with the cached `receiptToken`, `cid`, `fileExtension`, and `url`. The CLI skips re-uploading the binary and passes `receiptToken` straight to `/push/finalize`.

#### Phase 2: Dedicated Staged Base Model Upload Endpoint
- **Route**: `POST /api/repo/hash/:repoHash/push/basemodel-upload`
- **Content-Type**: `multipart/form-data`
- **Auth**: Required (`authorizedPk(res)`) + valid `baseModelUploadToken` bound to `pushSessionId` & `repoHash`
- **Form Fields**:
  - `baseModel`: binary file payload (CLI reads bytes and closes OS file handle prior to upload)
  - `pushSessionId`: UUID v4 of the active `PushSession`
  - `baseModelUploadToken`: JWT issued by `/push/manifest`
  - `sha256`: expected hex digest (verified server-side against uploaded bytes)
- **Server Behavior**:
  1. Verifies `baseModelUploadToken` signature, expiry, `pushSessionId`, `repoHash`, and caller principal (Owner/Admin).
  2. Verifies uploaded file SHA-256 matches the negotiated digest.
  3. Uploads file to IPFS/storage, obtaining `cid` and `url`.
  4. Stores the staged receipt on `PushSession` (does **not** update `Repository.baseModelHash` yet).
  5. Issues a signed `baseModelReceiptToken` JWT encoding `{ pushSessionId, repoHash, cid, fileExtension, sha256, url }`.
- **Response (`200 OK`)**:
  ```json
  {
    "data": {
      "baseModelReceiptToken": "jwt-base-model-receipt-token",
      "cid": "bafy...",
      "fileExtension": ".pt",
      "url": "https://ipfs.../bafy..."
    }
  }
  ```

#### Phase 3: `POST /api/repo/hash/:repoHash/push/finalize`

**Request Addition (`baseModelReceiptToken` optional string):**
```json
{
  "pushSessionId": "uuid-v4-push-session",
  "baseModelReceiptToken": "jwt-base-model-receipt-token",
  "commits": [ ... ]
}
```
- **No Change to Commit Canonical Signature**: `baseModelHash` remains a repository-level attribute authorized by the Admin's authenticated `PushSession`. The genesis commit's Ed25519 canonical payload schema is unchanged.
- **Atomic Persistence**: Inside the finalize transaction, the backend re-verifies that the repo has 0 commits and `baseModelHash == null` when `baseModelReceiptToken` is provided, persists `Repository.baseModelHash = cid` (and `IpfsObject` linkage) atomically with the persisted genesis commit(s) and branch HEAD update. If commit finalization fails, `Repository.baseModelHash` is NOT persisted.

**Response Addition (`baseModel` optional object):**
```json
{
  "data": {
    "success": true,
    "branchHead": "4a7d...authoritative-sha256",
    "commitHashMap": {
      "uuid-v4-commit-1": "4a7d...authoritative-sha256"
    },
    "baseModel": {
      "cid": "bafy...",
      "fileExtension": ".pt",
      "url": "https://ipfs.../bafy..."
    },
    "verificationStatus": "PENDING"
  }
}
```

#### Post-Finalization CLI Cleanup
Upon receiving `200 OK` from `/push/finalize`:
1. Updates `.flair/basemodel.json` to `status: "PUSHED"`, storing `cid`, `url`, and `pushedAt`.
2. Updates `.flair/repo.json` with `baseModelHash: cid` and `baseModel: { cid, url, extension }`.
3. Deletes the temporary staged binary copy in `.flair/.basemodel/` to avoid duplicating large model weights on disk.

### 4. Companion CLI Commands
- **`flair init`**: When base model files are detected (unless `--skip-base-model`), interactively prompts to stage a selected file locally via the offline staging helper.
- **`flair basemodel check`**: Displays local staged/pushed status from `.flair/basemodel.json`, plus remote status when a remote is linked.
- **`flair basemodel delete`**: If a base model is only locally staged (`status == "STAGED"`), unstages and removes the local staged copy offline without contacting the backend; if already pushed remotely, retains the existing admin remote delete flow.
- **`flair status`**: Reports Base Model status (`STAGED`, `PUSHED`, or `missing (required for first push)`).
- **`flair seqpush`**: Fails fast with an actionable error if a locally staged base model is pending, directing the user to use `flair push`.

### 5. Deprecation of Legacy Standalone `POST /api/repo/hash/:repoHash/basemodel/upload`
To enforce the rule that base models are uploaded only through `flair push` on the first commit:
- `POST /api/repo/hash/:repoHash/basemodel/upload` is marked **deprecated** on `flairhub-backend`.
- During the transition window, the backend must:
  1. Enforce the same Owner/Admin (`403`) + empty-repo 0-commits (`409`) + immutability (`409`) guards.
  2. Emit HTTP header `Deprecation: true` and include a deprecation warning alongside its standard response payload:
     ```json
     {
       "data": {
         "cid": "bafy...",
         "fileExtension": ".pt",
         "url": "https://..."
       },
       "warning": "DEPRECATED: Direct base model upload via /basemodel/upload is deprecated and will be discontinued. Stage locally with 'flair basemodel add' and upload via 'flair push'."
     }
     ```
- Once legacy CLI versions are retired, `/basemodel/upload` will be discontinued (`410 Gone`).

### 6. Database Schema Additions (`PushSession`)
Extend `PushSession` in `schema.prisma` with optional base model handshake fields:
- `baseModelMetadata Json?` (`{ fileName, fileExtension, sha256, size }`)
- `stagedBaseModelReceipt Json?` (`{ cid, fileExtension, sha256, url, receiptToken }`)

---

## Consequences
- **Positive**: `flair basemodel add` works 100% offline, aligning with Git-style local-first staging.
- **Positive**: Base model registration and the repository's first commit succeed or fail atomically—no orphaned base models or base-model-less genesis commits.
- **Positive**: Unauthorized non-admin users and non-genesis pushes are rejected upfront in `/push/manifest` before transferring large model weights.
- **Positive**: Retry-resume avoids re-uploading multi-hundred-MB base model weights if commit finalization fails after base model upload.
- **Trade-off**: Existing empty-repo pushes that previously omitted a base model must now stage a base model before pushing (unless the remote repository already has `baseModelHash` set).
