# Flair CLI SSH Authentication Architecture & Workflow Guide

This document describes the complete end-to-end architecture, security invariants, wire protocol, and operational workflows for Flair CLI's long-term **SSH Key Challenge-Response** authentication mechanism.

- **ADRs**: [CLI ADR 0007](./adr/0007-ssh-challenge-response-cli-auth.md), [CLI ADR 0005](./adr/0005-authoritative-session-expiry-and-status-verification.md)
- **Domain Glossary**: [GLOSSARY.md](../GLOSSARY.md) (**Principal**, **Auth Session**, **Session Token**, **SSH Auth Key**, **SSH Auth Challenge**)
- **OS `ssh-agent` Setup**: [SSH Setup Guide](./ssh-setup.md)

---

## 1. Architectural Overview

Flair separates **web authentication** from **long-term CLI authentication** while keeping protected backend API routes unified behind stateless JWT verification:

| Surface | Auth Mechanism | Session Token TTL | Renewal Behavior |
|---|---|---|---|
| **`flair_frontend` (Web)** | Google OAuth2 / Solana Wallet REST sign-in | **30 minutes** (`SESSION_JWT_EXPIRES_IN_SECONDS=1800`) | Standard web re-auth (unchanged; zero frontend UI changes required) |
| **`flair_cli` (Browser fallback)** | Browser callback (`/signin?cli_redirect=...`) | **30 minutes** (`auth_method: "browser"`) | Manual re-login on expiry (never silently switches to SSH) |
| **`flair_cli` (Primary long-term)** | **SSH Key Challenge-Response** (`POST /auth/ssh/challenge` → `POST /auth/ssh/verify`) | **15 minutes** (`CLI_SSH_JWT_EXPIRES_IN_SECONDS=900` / `cli_ssh_session_timeout_minutes: 15`) | **Transparent silent auto-renewal** on expiry or mid-flight `401` while `auth_method == "ssh"` |
| **Future HTTPS PATs (Reserved seam)** | `FLAIR_TOKEN=flair_pat_...` / `auth_method: "pat"` | Token-governed | Plugs cleanly into `AuthProvider` and backend `resolveAuthStrategy` |

### Core Architectural Properties
1. **Zero long-lived bearer secrets on disk**: Unlike static API tokens or refresh tokens, the long-lived credential is a standard OpenSSH Ed25519 private key (`~/.ssh/id_ed25519_flair`), optionally passphrase-protected and held in `ssh-agent`. FlairHub only stores the public key.
2. **One unified key per machine**: The same `ssh-ed25519` **SSH Auth Key** handles both CLI authentication and commit signing, strictly isolated via the `flair-ssh-auth-v1` domain-separation prefix.
3. **Canonical `User` identity resolution**: SSH authentication mints a standard HS256 `Session Token` with `sub: <User.principal>` (plus linked `walletAddress` when present), inheriting all repository ownership, Admin, and Contributor RBAC permissions across linked Google and Solana Wallet identities.
4. **Zero per-transaction DB/signature overhead**: Normal CLI requests (`push`, `pull`, `clone`, `branch`, `basemodel`) continue sending `Authorization: Bearer <jwt>` through stateless `jwtAuth`.
5. **Strict account-binding invariant**: An SSH key MUST already be linked to an existing `User` account (created via Google or Solana Wallet). Unknown keys are rejected with HTTP `401` and never auto-create orphan SSH-only accounts.

---

## 2. End-to-End Authentication & Auto-Renewal Flow

```mermaid
sequenceDiagram
    participant U as User / CLI Command
    participant C as flair_cli (FlairAutoRenewAuth)
    participant A as ssh-agent / ~/.ssh/id_ed25519_flair
    participant B as flairhub-backend (/auth/ssh/*)
    participant DB as MongoDB (AuthIdentity / SshAuthChallenge)

    U->>C: flair auth login (or flair push with expired SSH token)
    C->>C: Resolve key path & compute SHA256 fingerprint from .pub
    C->>B: POST /auth/ssh/challenge { fingerprint }
    B->>DB: Lookup AuthIdentity(provider=SSH, subject=fp) + linked User
    alt Key unregistered or revoked
        B-->>C: 401 Unauthorized
        C->>C: Clear session.json (if renewing) & stop retrying
    else Key registered
        B->>DB: Insert SshAuthChallenge (60s TTL, 32B nonce, consumed=false)
        B-->>C: 200 { challengeId, fingerprint, nonce, issuedAt, expiresAt, audience, payload }
        C->>C: Verify payload matches exact canonical flair-ssh-auth-v1 layout
        C->>A: Sign payload bytes (ssh-agent by exact fp first, else disk key)
        A-->>C: 64-byte Ed25519 signature (128-char hex)
        C->>B: POST /auth/ssh/verify { challengeId, fingerprint, signature }
        B->>DB: Atomic updateMany (consumed: false -> true, expiresAt > now)
        B->>B: Reconstruct flair-ssh-auth-v1 payload & verify Ed25519 signature
        B->>DB: Update AuthIdentity.lastUsedAt = now
        B-->>C: 200 { sessionToken (15m JWT), expiresAt, principal, walletAddress, sshFingerprint }
        C->>C: Save ~/.flair/session.json (auth_method="ssh", chmod 0600)
        C->>B: Normal API call with Authorization: Bearer <sessionToken>
        B-->>C: 200 OK (stateless jwtAuth, zero DB lookup)
    end
```

---

## 3. Domain-Separated Signing Contract (`flair-ssh-auth-v1`)

Because each machine uses a single `ssh-ed25519` key for both CLI authentication and commit signing, authentication signatures and commit signatures are cryptographically separated by payload format:

- **Commit signatures** sign canonical JSON objects starting with `{`.
- **SSH Auth Challenges** MUST sign the exact newline-delimited (`\n`) UTF-8 string prefixed with `flair-ssh-auth-v1`:

```text
flair-ssh-auth-v1
challengeId:<uuid>
fingerprint:<SHA256:...>
nonce:<64-char-hex>
issuedAt:<iso-8601-utc>
expiresAt:<iso-8601-utc>
audience:flairhub-cli
```

**Defense-in-depth client check**: Before invoking `ssh-agent` or the disk private key, `flair_cli` reconstructs the expected `flair-ssh-auth-v1` string from the structured challenge fields (`challengeId`, `fingerprint`, `nonce`, `issuedAt`, `expiresAt`, `audience == "flairhub-cli"`) and refuses to sign if the server-supplied `payload` differs by even a single byte.

---

## 4. Complete Operational Workflows

### 4.1 Interactive Workstation (One-Time Setup)

```bash
# 1. One-time initial onboarding via browser (Google OAuth2 or Phantom Solana wallet)
flair auth login --browser

# 2. Generate ~/.ssh/id_ed25519_flair, register with FlairHub (tagged with hostname/label),
#    and bind local CLI session to SSH auto-renewal
flair auth ssh setup --label "work-laptop"

# 3. Load your passphrase-protected key into ssh-agent (auto-detects CMD, PowerShell, Bash)
flair auth ssh env

# 4. Verify SSH agent and active session status
flair auth ssh status
flair auth status
```

### 4.2 Daily Login & Local Key Auto-Detection

Once your **SSH Auth Key** is registered:
- Running `flair auth login` **automatically detects your local Flair SSH Auth Key** and authenticates via SSH challenge-response in <1 second **without opening a browser**.
- Every subsequent authenticated command (`flair push`, `flair pull`, `flair clone`, `flair branch`, `flair basemodel`, etc.) silently renews the 15-minute `Session Token` whenever it expires—across hours, days, or weeks.
- If a local Flair SSH key exists on disk but is **not yet registered** on FlairHub, plain `flair auth login` prints a notice and falls back gracefully to browser sign-in.

```bash
flair auth login                  # Auto-detects local Flair SSH key; falls back to browser
flair auth login --ssh            # Strictly require SSH authentication (no browser fallback)
flair auth login --browser        # Force browser sign-in even when a local SSH key exists
flair auth login --force          # Force re-authentication even if current session is valid
flair auth login --key-path ~/.ssh/id_ed25519_flair
```

> Note: Passing browser-specific flags (`--browser`, `--no-browser`, or `--auth-url`) explicitly selects the browser login path unless `--ssh` is specified.

### 4.3 Headless Remote GPU Server (Zero Browser Required)

Remote training servers, cloud VMs, and containers do not need a browser or any frontend Settings UI:

```bash
# Step 1 — On the headless remote GPU server (runs 100% offline, zero auth needed):
flair auth ssh keygen --no-passphrase --label "gpu-box-1"
# Output prints the OpenSSH public key and the exact registration command.

# Step 2 — On any already-authenticated Flair CLI (e.g. your laptop):
flair auth ssh add --public-key "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5..." --label "gpu-box-1"
# Or from a copied .pub file:
flair auth ssh add --public-key-file ./gpu_box_1.pub --label "gpu-box-1"

# Step 3 — Back on the headless GPU server:
flair auth login --ssh
flair auth status
```

Only the **public key** ever leaves the GPU server; the private key stays strictly local on that machine.

### 4.4 Multi-Machine Key Management & Revocation

Each workstation or GPU box gets its own keypair and optional `label`, tracked independently with `createdAt` and `lastUsedAt`:

```bash
# List all registered SSH Auth Keys on your account
flair auth ssh list

# Revoke a lost laptop or decommissioned GPU server by key ID or SHA256 fingerprint
flair auth ssh revoke <key-id-or-SHA256-fingerprint>
```

**Revocation behavior**:
- Deleting a key via `flair auth ssh revoke` immediately blocks all future SSH challenges/renewals and all commit signatures from that key.
- Because `jwtAuth` remains stateless (zero DB lookup per API request), any already-issued CLI `Session Token` expires naturally within at most **15 minutes** (`CLI_SSH_JWT_EXPIRES_IN_SECONDS=900`).
- If you revoke the key currently bound to the machine running the command, `flair_cli` also clears local `~/.flair/session.json` immediately.

---

## 5. Key Resolution Order & Passphrase Fallback Matrix

`flair_cli` never blindly guesses unrelated GitHub or personal SSH keys from `ssh-agent`.

### Key Path Precedence
1. Explicit CLI option: `--key-path <path>`
2. Environment variable: `FLAIR_SSH_KEY_PATH`
3. User config (`~/.flair/config.yaml`): `ssh_key_path`
4. Built-in default: `~/.ssh/id_ed25519_flair`

### Signing Resolution
1. Compute the canonical `SHA256:...` fingerprint from `<key_path>.pub` (or derive from an unencrypted private key if `.pub` is absent).
2. Search `ssh-agent` for that **exact fingerprint** first. If loaded, sign silently with zero passphrase prompt.
3. If not in `ssh-agent`, read `<key_path>` from disk:

| Disk Key State | Environment | Behavior |
|---|---|---|
| **Unencrypted** (`--no-passphrase`) | Interactive or headless/CI | Signs silently |
| **Passphrase-protected** | Interactive TTY | Prompts once for passphrase (valid for the 15-min token window) and prints a tip to run `flair auth ssh env` |
| **Passphrase-protected** | Non-interactive / background script | Fails fast (`SshKeyPassphraseRequiredError`) with instructions to load into `ssh-agent` or generate an unencrypted machine key |

---

## 6. Session State Machine & Strict `logout` Invariants

Flair stores the active local session at `~/.flair/session.json` (`0600` permissions on POSIX):

```json
{
  "token": "eyJhbGciOiJIUzI1NiIs...",
  "principal": "google:111456799806545722281",
  "wallet_address": "OptionalLinkedSolanaWalletAddress",
  "expires_at": "2026-12-06T12:15:00Z",
  "auth_method": "ssh",
  "ssh_fingerprint": "ssh:SHA256:...",
  "key_path": "/home/user/.ssh/id_ed25519_flair"
}
```

### Exact State Transitions

| State of `session.json` | Token Status | Behavior on CLI Commands / `flair auth status` |
|---|---|---|
| **Absent** (never logged in, or after `flair auth logout`) | N/A | **NEVER auto-authenticates** even if `~/.ssh/id_ed25519_flair` exists on disk. `flair auth status` prints `Not logged in` (exit `0`). |
| **`auth_method: "browser"`** (or legacy file) | Valid | Uses cached JWT directly (zero extra network calls). |
| **`auth_method: "browser"`** | Expired or HTTP `401` | Clears `session.json` and fails cleanly. **NEVER auto-authenticates via SSH.** |
| **`auth_method: "ssh"`** | Valid | Uses cached JWT directly (zero extra network calls). |
| **`auth_method: "ssh"`** | Locally expired (within 10s skew) | Silently runs SSH challenge-response, saves fresh 15-min JWT, and continues transparently. (When `--offline` is passed to `status`, preserves the SSH binding without clearing `session.json`.) |
| **`auth_method: "ssh"`** | Mid-flight HTTP `401` (e.g. secret rotation) | `FlairAutoRenewAuth` performs **at most one** silent SSH renewal and retries the request. |
| **`auth_method: "ssh"`** | Renewal returns HTTP `401` (key revoked) | Immediately clears `session.json`, stops retrying (no loop), and exits with code `2`. |
| **`flair auth logout`** | Any (including expired at the exact moment of logout) | Directly deletes `session.json` without triggering renewal; CLI stays genuinely logged out until explicit `flair auth login`. |

---

## 7. Common Principal Compatibility & Future HTTPS PAT Seam

- **Common Principal Compatibility**: `POST /auth/ssh/verify` returns both canonical `principal` (`User.principal`) and linked `walletAddress` (if a Solana wallet is attached to the account). CLI authorization helpers (such as `flair basemodel` owner/admin checks and `flair push` merge-policy checks) match uniformly against both `session.principal` and `session.wallet_address`.
- **Future HTTPS Personal Access Tokens (PATs)**:
  - `flair_cli/core/auth_providers.py` defines an extensible `AuthProvider` registry (`browser`, `ssh`, `pat`) and reserves `FLAIR_TOKEN=flair_pat_...` in `resolve_env_pat_token()` / `FlairAutoRenewAuth`.
  - `flairhub-backend/src/middleware/auth/authHandler.ts` reserves `FLAIR_PAT_PREFIX = 'flair_pat_'` inside `resolveAuthStrategy()`, allowing scoped HTTPS PAT verification to be plugged in later without refactoring CLI commands or breaking SSH/browser auth.

---

## 8. Configuration & Environment Reference

| Setting / Env Var | Default | Purpose |
|---|---|---|
| `FLAIR_SSH_KEY_PATH` / `config.ssh_key_path` | `~/.ssh/id_ed25519_flair` | Path to the Flair SSH Auth Key private key |
| `CLI_SSH_JWT_EXPIRES_IN_SECONDS` / `config.cli_ssh_session_timeout_minutes` | `900`s / `15` min | CLI SSH Session Token TTL (aligned across backend & CLI) |
| `config.session_timeout_minutes` | `30` min | Fallback timeout for opaque non-JWT browser tokens |
| `FLAIR_API_BASE` / `config.api_base_url` | Backend API URL | FlairHub backend endpoint for SSH challenge & API calls |
| `FLAIR_AUTH_URL` / `config.auth_url` | Frontend `/signin` URL | Shared browser sign-in page for initial onboarding |
| `FLAIR_TOKEN` *(reserved)* | Unset | Reserved extension point for future `flair_pat_...` HTTPS PATs |
