# ADR 0008: Local Credential CLI Authentication, Independent Login Pathways, and Pluggable Session Store

## Status
Accepted (refines [ADR 0007](./0007-ssh-challenge-response-cli-auth.md) Decision 5 regarding plain `flair auth login`)

## Context
Following `flairhub-backend` [ADR 0006](../../../flairhub-backend/docs/adr/0006-local-password-auth-and-refresh-tokens.md), FlairHub supports **Local Credential** authentication (`username`/`email` + password, `local:<uuid>` **Principal**, 15-minute HS256 **Session Token**, and single-use rotating **Refresh Token**). Previously, `flair_cli` only supported browser OAuth/Wallet callbacks and SSH challenge-response — and plain `flair auth login` silently hijacked browser sign-in whenever a local `~/.ssh/id_ed25519_flair` key existed.

## Decisions

1. **Three Explicit, Independent `flair auth login` Pathways**:
   - `flair auth login` (default, plus explicit `--browser`, `--no-browser`, `--auth-url`) always opens the FlairHub frontend sign-in flow, where users choose OAuth, Solana Wallet, or Local Credential in the browser. A local SSH key no longer silently overrides plain `flair auth login`.
   - `flair auth login --ssh [--key-path <path>]` explicitly runs SSH Key Challenge-Response authentication (`auth_method: "ssh"`).
   - `flair auth login --username <user_or_email> [--password <pw>]` (plus `-u`, `-p`, `--password-stdin`, and `--local`) explicitly authenticates via `POST /auth/signin/password` (`auth_method: "password"`) directly in the terminal without opening a browser, prompting with masked input for any omitted credential.
   - Method selectors (`--browser`/`--no-browser`/`--auth-url`, `--ssh`/`--key-path`, and `--local`/`--username`/`--password`/`--password-stdin`) are mutually exclusive.

2. **CLI Scope Strictly Limited to Login, Status, Refresh, and Single-Device Logout**:
   - Account lifecycle management (registration, email verification, username/password changes, password recovery, credential linking) and cross-device session revocation (`POST /auth/logout-all`) remain strictly in `flair_frontend` / `flairhub-backend`.
   - `flair auth logout` revokes **only this machine's** Refresh Token family via `POST /auth/logout` (best-effort with short timeout so offline logout still clears local state) and deletes local `session.json`. The CLI intentionally does not expose `--all` / cross-device logout authority.

3. **Browser Callback Safety for `local:<uuid>`**:
   - When a user signs in with a Local Credential via the browser callback (`flair auth login`), `CallbackHandler` accepts `principal=local:<uuid>` (and optional `username`) as `auth_method: "browser"` and never accepts a long-lived `refreshToken` over localhost redirect URL query parameters.

4. **Pluggable `SessionStore` & Locked Atomic Refresh Rotation**:
   - Introduce a `SessionStore` protocol in `flair_cli/core/session.py` backed by `FileSessionStore` (`~/.flair/session.json`, `0o600`, atomic temp-file swap) so future OS credential managers (Windows Credential Manager, macOS Keychain, Linux Secret Service) and HTTPS PATs drop in cleanly.
   - Plug `PasswordAuthProvider` into the `AuthProvider` and `FlairAutoRenewAuth` seam so expired 15-minute access JWTs silently rotate via `POST /auth/refresh`.
   - Guard `POST /auth/refresh` with a cross-platform file lock + post-lock re-read so concurrent CLI commands reuse a freshly rotated token instead of re-sending an already-consumed Refresh Token and tripping backend `REFRESH_TOKEN_REUSED` family revocation.

5. **Non-Intrusive `flair auth ssh setup`**:
   - When already authenticated via `auth_method == "password"`, running `flair auth ssh setup` registers the SSH Auth Key for commit signing without overwriting the active `password` session.

## Considered Options
- **Keeping SSH auto-detection on plain `flair auth login`**: Rejected because users with a local SSH key could not reach the browser sign-in flow without `--browser`, breaking parity across auth pathways.
- **Exposing registration, password reset, and `logout --all` in the CLI**: Rejected to keep credential administration and cross-device revocation centralized in `flair_frontend` and `flairhub-backend`.
- **Requiring OS `keyring` immediately**: Deferred behind the `SessionStore` protocol to avoid immediate cross-platform native backend packaging issues while preserving a zero-rewrite upgrade path.

## Consequences
- All auth pathways (Browser OAuth/Wallet/Local, CLI SSH, CLI Local Credential) work independently and predictably.
- Existing tests or scripts relying on plain `flair auth login` to auto-select SSH must pass `flair auth login --ssh`.
- Concurrent CLI invocations sharing a `password` session cannot accidentally invalidate their Refresh Token family.
