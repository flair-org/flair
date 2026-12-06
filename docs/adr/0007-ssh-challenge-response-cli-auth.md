# ADR 0007: Long-Term CLI Authentication via SSH Challenge-Response (with Extensible Auth Strategy Seam)

## Status
Accepted

## Context
Following [ADR 0005](./0005-authoritative-session-expiry-and-status-verification.md), Flair aligned `flair_cli` with `flairhub-backend`'s 30-minute stateless `Session Token` expiry. While a 30-minute REST session is appropriate for `flair_frontend`, forcing CLI users to reopen a browser and re-authenticate every 30 minutes during long ML training, commit, and push workflows creates severe UX friction—and is impractical on headless remote GPU servers. At the same time, web frontend REST authentication must remain untouched and no new frontend Settings UI should be required.

## Decisions

1. **SSH Key Challenge-Response Minting Short-Lived Session Tokens**:
   - The CLI uses a registered **SSH Auth Key** (`ssh-ed25519`, already stored in `AuthIdentity(provider: SSH)` for commit signing) to authenticate via a two-step backend handshake (`POST /auth/ssh/challenge` → Ed25519 sign → `POST /auth/ssh/verify`).
   - Verification mints a standard short-lived HS256 **Session Token** (`CLI_SSH_JWT_EXPIRES_IN_SECONDS=900`, 15-minute default) whose `sub` is the linked `User`'s canonical **Principal**, with additive audit claims (`authMethod: "ssh"`, `sshFingerprint`).
   - All regular API calls continue sending `Authorization: Bearer <jwt>` through the existing stateless `jwtAuth` middleware with zero per-request database or signature overhead.

2. **Unified Per-Machine Key with Documented Domain-Separated Payload**:
   - One Ed25519 **SSH Auth Key** per machine handles both CLI authentication and commit signing.
   - To make cross-protocol signature replay impossible, **SSH Auth Challenges** MUST be signed over the exact newline-delimited payload prefixed with `flair-ssh-auth-v1` (distinct from canonical JSON commit payloads):
     ```text
     flair-ssh-auth-v1
     challengeId:<uuid>
     fingerprint:<SHA256:...>
     nonce:<hex>
     issuedAt:<iso-utc>
     expiresAt:<iso-utc>
     audience:flairhub-cli
     ```

3. **Multi-Machine & Headless Enrollment Without Frontend UI**:
   - Users can register multiple independently revocable keys (one per workstation or headless GPU server) with optional `label` (defaulting to hostname) and `lastUsedAt` metadata via `flair auth ssh keygen | setup | add | list | revoke`.
   - Headless machines run `flair auth ssh keygen` locally (zero auth required), and any already-authenticated CLI registers that public key via `flair auth ssh add --public-key "<pubkey>" --label "<name>"`.

4. **Deterministic Key Selection & Passphrase / `ssh-agent` Fallback**:
   - Key path resolves deterministically: explicit `--key-path` → `FLAIR_SSH_KEY_PATH` → `config.ssh_key_path` → `~/.ssh/id_ed25519_flair`. Unrelated keys in `ssh-agent` are never guessed.
   - The CLI computes the target key's fingerprint from its `.pub` file, checks `ssh-agent` first by fingerprint (zero prompt when loaded), and falls back to reading the disk key: signing silently if unencrypted, prompting once in an interactive TTY with a `flair auth ssh env` hint if encrypted, or failing fast with clear instructions in non-interactive shells.

5. **Explicit SSH Session Binding & Strict `logout` Semantics**:
   - `session.json` records `auth_method` (`"browser"` | `"ssh"`, extensible to `"pat"`), plus `ssh_fingerprint` and `key_path` for SSH-bound sessions.
   - Silent auto-renewal on local expiry or HTTP `401` runs **strictly** when `session.json` is present and bound with `auth_method == "ssh"`.
   - Running `flair auth logout` deletes `session.json`, leaving the CLI genuinely logged out; expired non-SSH sessions or logged-out states MUST NOT silently auto-authenticate via SSH on subsequent commands.
   - If the backend rejects an SSH challenge or verification with `401` (e.g., the key was revoked), the CLI clears `session.json` and stops retrying.
   - `flair auth login` checks for a configured local Flair SSH key and authenticates directly via SSH without opening a browser (unless `--browser` is passed, or no local key exists). _(Superseded by [ADR 0008](./0008-local-credential-cli-auth-and-login-refactor.md): plain `flair auth login` now always opens browser sign-in, and SSH login is invoked explicitly via `flair auth login --ssh`.)_

6. **Canonical Principal & Common Auth Compatibility**:
   - `POST /auth/ssh/verify` returns canonical `principal` plus linked `walletAddress` (if any) so `session.json` works uniformly across Google-only, Wallet-only, and multi-identity accounts.
   - CLI authorization checks (such as `basemodel` owner/admin checks) match against both `session.principal` and `session.wallet_address`.

7. **Future HTTPS PAT Extensibility Seam**:
   - SSH is the primary CLI authentication mechanism, not the only permanent one.
   - `flair_cli` structures credential resolution and token renewal behind a pluggable auth-method seam (`auth_method` in `session.json` + provider dispatch in session/HTTP client helpers) so HTTPS Personal Access Tokens (`flair_pat_...`, via `FLAIR_TOKEN` or `auth_method: "pat"`) can be added in the future without modifying commands or breaking SSH/browser auth.

## Considered Options
- **Personal Access Tokens (PATs) as primary mechanism**: Deferred for future addition. Long-lived bearer secrets on disk carry higher leak risk than SSH private keys, whereas developers already provision SSH keys for commit signing.
- **CLI-only OAuth Refresh Tokens**: Rejected as primary because it introduces stateful refresh-token rotation and still leaves headless GPU enrollment needing a browser/device flow.
- **Per-request HTTP SSH signing**: Rejected because it adds Ed25519 verification and MongoDB lookups to every API request, contradicting ADR 0005's zero-overhead transaction guarantee.
- **OAuth Device-Code flow for headless servers**: Rejected because it requires building new `flair_frontend` UI pages.
- **Always auto-login whenever `~/.ssh/id_ed25519_flair` exists**: Rejected because it would break `flair auth logout` and account switching.

## Consequences
- CLI users stay authenticated across days or weeks on both laptops and headless GPU servers without re-opening a browser every 30 minutes.
- `flair_frontend` authentication and UI remain completely untouched.
- Revoking an **SSH Auth Key** immediately blocks future renewals and commit signatures, with at most a 15-minute window for any already-issued stateless JWT.
- HTTPS PAT support can be plugged into the same credential-provider seam when needed for CI/CD or non-SSH environments.
