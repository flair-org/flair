# Flair CLI Domain Glossary

Core domain language for the Flair CLI model-weight version control and federated learning system.

## Roles & Identity

**Admin**:
A repository maintainer with authority to register the base model, configure repository governance, and publish federated merge commits.
_Avoid_: Superuser, root, owner, manager

**Contributor**:
A participant who clones a repository, pulls model weights, trains locally, and submits validated parameter updates for merge.
_Avoid_: Worker, client, agent, node

## Model Lifecycle & Storage

**Base Model**:
The immutable founding model weights registered atomically with a repository's first (genesis) commit by an Admin through the Push Manifest Handshake, serving as the mandatory root ancestor for all subsequent commits and parameter deltas.
_Avoid_: Pretrained model, seed weights, root model

**Staged Base Model**:
A Base Model file copied into `.flair/.basemodel/` and tracked in `.flair/basemodel.json` (`status: "STAGED"`) offline via `flair basemodel add` or `flair init` prior to the repository's first push. Mutable while unpushed; immutable once finalized on FlairHub.
_Avoid_: Pending base model, cached base model, local base weights

**Storage Object**:
An immutable binary artifact (such as a Base Model, commit parameter weights, or an optional Zero-Knowledge Proof artifact) stored in FlairHub's object storage and referenced by repositories and commits.
_Avoid_: IPFS object, raw blob, S3 file

**Upload Grant**:
A short-lived, session-scoped authorization allowing a client to transfer a binary artifact directly to a staged location in object storage.
_Avoid_: Presigned token, storage ticket, S3 link

**Staged Upload**:
An unfinalized binary artifact residing in an isolated staging area of object storage pending integrity verification and promotion to an immutable **Storage Object**.
_Avoid_: Temp file, pending upload, draft blob

**Upload Receipt**:
A server-signed proof confirming that a **Staged Upload** has been verified and bound to a **Storage Object**, required to finalize a **Push Session** or commit.
_Avoid_: Upload ack, S3 confirmation, storage token

**Shared Folder**:
The separate federated-training staging area for transient training metrics and pickled models, strictly distinct from versioned **Checkpoint Commit** and **Delta Commit** storage.
_Avoid_: Commit store, delta bucket, model history

**Staged Metrics**:
The uncommitted evaluation and training metrics waiting to be embedded into the next **Checkpoint Commit** or **Delta Commit** and cleared once that commit is finalized. Distinct from transient **Shared Folder** metrics.
_Avoid_: Run logs, telemetry dump, experiment history, pending stats

**Metrics Exporter**:
The standalone `flair-export` companion tool that validates and writes **Staged Metrics** into a **Local-First Workspace** from a training run without duplicating authentication, commit signing, or upload logic.
_Avoid_: Metric SDK, second Flair client, experiment tracker, log scraper

**Checkpoint Commit**:
A commit storing a complete snapshot of all model parameters, serving as a bounded reconstruction anchor created at genesis, architecture or class-space changes, merges, reverts, or when delta promotion thresholds are reached.
_Avoid_: Full commit, snapshot commit, baseline

**Delta Commit**:
A commit recording only the losslessly compressed mathematical difference between updated model weights and its parent commit, stored without a duplicate full parameter snapshot on FlairHub.
_Avoid_: Diff commit, incremental commit, gradient update, checkpoint-direct delta

**Artifact Encoding**:
The mandatory payload classification distinguishing whether a commit's stored binary contains complete model weights (`FULL_PARAMETERS`) or a parent-chained update (`DELTA`), kept separate from `commitType`.
_Avoid_: Commit type alias, legacy flag, unknown encoding

**Artifact Hash**:
The cryptographic digest of the exact uploaded parameter artifact bytes, verified by FlairHub for wire integrity without decompressing or understanding tensor formats.
_Avoid_: Model hash, weight hash

**Reconstructed State Hash**:
The cryptographic digest of a commit's canonicalized, uncompressed full model parameter state, signed as a provenance assertion by the client and verified locally after reconstruction.
_Avoid_: Param hash, file hash, upload digest

**Artifact Codec**:
The declared, versioned compression and encoding format describing how a parameter artifact must be decoded (lossless by default; any future lossy codec marks the commit approximate).
_Avoid_: Zip format, compression flag

**4-Step Commit Lifecycle**:
The atomic sequence (`add` → `params create` → `commit` → `push`) required to stage, record, attest, and publish model weights. Neither Zero-Knowledge Proof generation nor `flair eval` evaluation is required as part of the core lifecycle.
_Avoid_: 5-Step Commit Lifecycle, commit workflow, staging pipeline

**Federated Merge**:
The process where an Admin combines one or more Contributor parameter updates and stages an authoritative checkpoint commit on a branch.
_Avoid_: Weight aggregation, Git merge, sync

**Merge Checkpoint**:
A checkpoint commit created by a federated merge that records full model parameters and combines model history from multiple parent commits; its ordered parent references preserve the primary lineage and merged sources.
_Avoid_: Merge commit type, merged commit, merge snapshot, federated merge commit

**Merged Parent Hashes**:
The ordered cryptographic hashes of all parent commits whose parameter weights were combined into a merge checkpoint.
_Avoid_: Merge parents, merged commits, parent hashes

## Verification & Proofs

**Zero-Knowledge Proof (ZKP)**:
An optional succinct cryptographic proof generated via EZKL by the standalone `flair-zkp` package demonstrating quantized execution of model inference or metric computation without exposing private weights or evaluation inputs. It does not prove training data provenance, training execution, metric honesty, or contributor identity.
_Avoid_: ZKML proof, audit proof, validity token, proof of training

**Commit Attestation**:
The provenance proof recorded for a pushed commit — either cryptographic Ed25519 signing via a registered **SSH Auth Key** (`SSH`) or bearer-authenticated session proof (`SESSION`) — distinct from ZKML proof verification (`Commit.verified`).
_Avoid_: Commit verification, commit auth, signature status

## Remote Synchronization

**Push Manifest**:
A structured specification generated by the CLI during `flair push` describing the repository target, branch ref, and local commit DAG to negotiate required artifact transfers with the backend.
_Avoid_: Push payload, push request, sync packet

**Push Handshake**:
The negotiation phase of `flair push` where the backend evaluates the Push Manifest and responds with the exact set of missing commits and parameter artifacts to be transferred.
_Avoid_: Upload negotiation, push sync, pack negotiation

**Manifest Push**:
A synchronization workflow that negotiates the local commit DAG, transfers only missing artifacts, and finalizes new commits as a batch.
_Avoid_: Sequential push

**Sequential Push (seqpush)**:
A compatibility and diagnostic workflow (`flair seqpush`) that publishes each commit through its own five-request creation sequence rather than negotiating and finalizing a batch.
_Avoid_: Legacy push, direct push, slow push

**Commit Hash Reconciliation**:
The atomic process where the CLI replaces temporary local commit UUIDs and parent pointers with the authoritative SHA-256 hashes returned by the backend after push completion.
_Avoid_: Hash overwrite, commit remapping, commit sync

**Local-First Workspace**:
A Flair repository initialized and operated entirely on the local machine with offline UUID v4 identifiers, requiring no backend communication until an explicit push.
_Avoid_: Offline repo, unlinked repo, detached workspace

**Local Commit Identity**:
A client-generated identifier (UUID v4) for a commit before it receives its authoritative FlairHub identity upon push finalization.
_Avoid_: Remote commit hash, temporary hash

**Authoritative Commit Hash**:
The server-assigned SHA-256 identity of a commit after its attested metadata and stored parameter artifacts have been validated and persisted.
_Avoid_: Local commit UUID, temporary commit hash

**Chain Hash**:
A client-computed cryptographic digest over a commit's immutable content and its parent commit's Chain Hash, enabling offline tamper detection independent of UUID-to-Authoritative Commit Hash reconciliation.
_Avoid_: Local commit hash, merkle id, content id

**Local Commit Signature**:
An offline-verifiable Ed25519 signature created with an **SSH Auth Key** over a commit's **Chain Hash**, distinct from push-time **Commit Attestation** over the server-bound payload.
_Avoid_: Draft signature, offline attestation, commit token

**Evaluation Record**:
An immutable, signed sidecar artifact binding a commit, a registered evaluator script hash, a dataset fingerprint, runtime environment metadata, computed metrics, and a trust tier without mutating the commit itself.
_Avoid_: Inline eval, commit metric log, benchmark dump

**Review Record**:
An immutable, signed sidecar artifact recording an approval or rejection decision against a commit or branch by a repository participant holding an existing Flair role.
_Avoid_: Commit approval field, sign-off flag, PR review

**Evaluator**:
A registered, immutable script and metric specification stored in the repository to compute model metrics deterministically from reconstructed weights and a local dataset path.
_Avoid_: Benchmark script, test harness, metric hook

**Dataset Fingerprint**:
A manifest listing each dataset file's SHA-256 digest and a combined root hash, proving which dataset version was referenced without storing or proving the quality of the underlying data.
_Avoid_: Dataset hash, data snapshot, data backup

**Metric Trust Tier**:
The provenance classification attached to every metric — `self-reported` (entered manually or exported), `evaluated-local` (computed by `flair eval` and unsigned or signed by the commit signer), or `evaluated-independent` (computed and signed by a different trusted identity than the commit signer).
_Avoid_: Confidence level, verification badge, metric status

**Evaluator Sandbox**:
A lightweight, daemonless OS isolation layer (no Docker) that executes a registered **Evaluator** without network access, with read-only inputs and ephemeral scratch storage, and records its actual **Isolation Level** in the **Evaluation Record**.
_Avoid_: Container runner, Docker eval, VM sandbox

**Isolation Level**:
The honest classification of how strongly an **Evaluator** ran: `strict` (network blocked and read-only filesystem allowlist via `bwrap` or `sandbox-exec`), `partial` (process-tree resource/timeout containment without network or filesystem isolation, such as a Windows Job Object), or `none` (direct unsandboxed subprocess).
_Avoid_: Safe mode, sandbox flag, security score

**Audit Pack**:
A deterministic, signed evidence bundle generated from a commit's lineage containing verification results, provenance, evaluation records, review records, structural change summaries, and an explicit limitations statement.
_Avoid_: Compliance certificate, audit report, model dossier

## Security & Authentication

**Principal**:
A unique, immutable identity identifier in FlairHub, represented by a Solana base58 wallet address, a Google OAuth subject (`google:<sub>`), an SSH key fingerprint (`ssh:SHA256:<digest>`), or a local account identifier (`local:<uuid>`).
_Avoid_: Account ID, user token

**Local Credential**:
A username-and-password authentication identity linked to a User and backed by a verified email address for sign-in and account recovery.
_Avoid_: Password account, basic auth, native login

**Refresh Token**:
A long-lived, revocable, single-use credential used to mint a fresh Session Token without re-entering credentials, rotating on every use within a session family.
_Avoid_: Persistent session, remember-me token, long-lived JWT

**Email Verification Token**:
A short-lived, single-use proof sent to an email address to confirm ownership during registration or an email change.
_Avoid_: Activation code, signup link, confirm token

**Password Reset Token**:
A short-lived, single-use proof sent to a verified email address authorizing a User to set a new password and revoke existing sessions.
_Avoid_: Recovery link, reset code, forgot-password token

**Auth Session**:
A time-bounded authenticated period granted to a Principal by FlairHub, governed by the cryptographic expiration embedded in its Session Token.
_Avoid_: Login timeout, local session, CLI session

**Session Token**:
The signed bearer credential issued by FlairHub upon authentication that encodes the Principal and the Auth Session's authoritative expiration timestamp.
_Avoid_: Auth cache, login cookie, raw token

**Sign-In Challenge**:
A short-lived cryptographic nonce message signed by a Solana wallet solely to prove key ownership during initial authentication, distinct from the resulting Auth Session.
_Avoid_: Login token, session challenge

**SSH Auth Key**:
An Ed25519 SSH keypair whose public key is linked to a User in FlairHub to authenticate long-term CLI sessions and sign commits.
_Avoid_: CLI key, API key, SSH token, machine key

**SSH Auth Challenge**:
A short-lived, single-use cryptographic nonce issued by FlairHub and signed by an SSH Auth Key to prove key possession and mint a Session Token.
_Avoid_: SSH nonce, login ticket, auth payload

**SSH Agent Activation Script**:
A platform-specific script (`.cmd` for Command Prompt, `.ps1` for PowerShell, or `.sh` for Bash) generated by `flair auth ssh env` to ensure the system `ssh-agent` service is running and load the user's signing key into memory.
_Avoid_: SSH bootstrap, key runner, agent loader

**Terminal Environment Detection**:
The automatic runtime inspection mechanism that identifies whether the calling session is Windows Command Prompt (CMD), PowerShell, Git Bash, or a POSIX shell without requiring manual `--shell` parameters.
_Avoid_: OS guessing, terminal sniffing

