# Bugfix Report: Auth Session Expiry Mismatch

**Date:** 2026-12-02
**Status:** Fixed

## Description of the Issue

`flair auth status` reported an active authenticated session (`Logged in as <principal> (expires: ...)`) while authenticated commands such as `flair basemodel add` failed with HTTP `401 Unauthorized` from `flairhub-backend`. Following the CLI's error advice (`flair auth login`) without `--force` then reported `You are already logged in`, forcing users to pass `--force` to recover.

**Reproduction steps:**
1. Sign in via `flair auth login` (for example, reusing an older cached JWT from `flair_frontend`'s `localStorage`, or when `flairhub-backend`'s `SESSION_JWT_EXPIRES_IN_SECONDS` is shorter than the CLI's local `session_timeout_hours` default of 168h).
2. Wait until the backend JWT's `exp` claim passes (while the CLI's locally fabricated `expires_at` is still in the future).
3. Run `flair auth status` — it prints green `Logged in as ...`.
4. Run `flair basemodel add <model>` — the backend rejects the expired JWT with `401 Unauthorized`, and `flair auth login` (without `--force`) still claims the user is already logged in.

**Impact:** High — affects every CLI user whose cached Session Token expires earlier than the CLI's fabricated 7-day local timestamp, or when backend JWT signing keys/TTLs change. Causes confusing `401` errors contradicted by `flair auth status`.

## Investigation Summary

- **Symptoms examined:** `flair auth login --force` printed a 7-day local expiry (`2026-12-08...`) and immediately unblocked `flair basemodel add`, whereas prior to `--force`, `flair auth status` reported logged in while upload returned unauthorized.
- **Code inspected:**
  - `flair/flair_cli/cli/auth.py` (`_browser_login`, `CallbackHandler`, `status`)
  - `flair/flair_cli/core/session.py` (`load_session`, `save_session`, `Session`)
  - `flair/flair_cli/core/config.py` (`FlairConfig.session_timeout_hours`)
  - `flair/flair_cli/cli/utils/errors.py` (`handle_cli_exception`)
  - `flairhub-backend/src/controllers/auth.controller.ts` (`SESSION_JWT_EXPIRES_IN_SECONDS`, `signIn`, `googleSignIn`)
  - `flairhub-backend/src/middleware/auth/jwtAuth.ts` (`jwt.verify` with HS256)
  - `flairhub-backend/config.ts` and `.env.example`
  - `flairhub-backend/src/lib/auth/identity/index.ts` (`listIdentitiesForUser`)
  - `flair_frontend/src/app/signin/page.tsx` (`redirectToCli` forwarding cached `localStorage` JWT)
- **Hypotheses tested:**
  - Confirmed `flairhub-backend` strictly enforces JWT `exp` inside `jwt.verify(..., { algorithms: ['HS256'] })`, while `flair_cli` never inspected JWT `exp` or wallet `Expiration Time`.
  - Confirmed `flair_frontend` forwards previously cached browser JWTs to `cli_redirect`, causing the CLI to stamp a fresh 7-day local expiry on top of an older token.
  - Confirmed `flair_cli` HTTP `401` handling did not clear `session.json`.
  - Identified a separate side-issue in `flair_cli/cli/basemodel.py` (`_check_user_authorization` requiring `session.wallet_address`) which is tracked separately out of scope for this bugfix.

## Discovered Root Cause

The CLI maintained a locally fabricated `expires_at` timestamp (`now + session_timeout_hours`) completely decoupled from the cryptographic expiration embedded in the Session Token (`exp` for JWTs / `Expiration Time` for `universal` wallet tokens), never validated token `exp` on `load_session()`, never verified live session acceptance in `flair auth status`, and never invalidated `session.json` upon receiving HTTP `401`. Meanwhile, `flairhub-backend` hardcoded a 7-day default inline in `auth.controller.ts` without centralizing it in `config.ts`, validating env values, or returning `expiresAt` in sign-in responses.

**Defect type:** State / Contract Desynchronization (decoupled client-side TTL vs authoritative token expiry) + Missing Stale-Session Invalidation

**Why it occurred:**
1. Why did `flair basemodel add` return `401` while `flair auth status` said `Logged in`? Because `flair auth status` checked only local `session.expires_at`, while the backend validated the JWT's `exp` claim.
2. Why did `session.expires_at` disagree with the JWT's `exp`? Because `_browser_login` ignored the token's embedded expiry and computed `datetime.utcnow() + timedelta(hours=cfg.session_timeout_hours)`.
3. Why wasn't the mismatch caught on subsequent commands or re-login? Because `load_session()` never decoded token expiry, and `handle_cli_exception()` never cleared `session.json` on HTTP `401`.
4. Why were defaults inconsistent and overly long? Because backend and CLI defined independent 7-day defaults in separate places instead of sharing a standardized 30-minute (`1800s`) web-session default with embedded `exp` as the single source of truth.

**Contributing factors:**
- Browser sign-in reuses cached `localStorage` JWTs when authorizing the CLI.
- `CallbackHandler._send_response` rendered unescaped error query strings in HTML (reflected XSS risk, hardened as part of this fix).
- `listIdentitiesForUser` executed a redundant duplicate `findMany` query on `GET /auth/identities`.

## Resolution for the Issue

**Changes made:**
- `flair_cli/core/session.py` — Added `extract_token_expiry()`, `is_expiry_passed()` (with 10s clock-skew buffer matching `flair_frontend`), `resolve_session_expiry()`, and `has_stored_session_file()`. Updated `load_session()` to treat embedded JWT `exp` / `universal` wallet `Expiration Time` as the single source of truth, auto-clearing expired sessions. Hardened `save_session()` with `model_dump_json()` and `0o600` POSIX permissions.
- `flair_cli/core/config.py` & `flair_cli/cli/config.py` — Standardized canonical fallback `DEFAULT_SESSION_TIMEOUT_MINUTES = 30` (1800s, strictly for opaque/non-JWT tokens) while preserving backwards-compatible `session_timeout_hours` and positive-value input validation.
- `flair_cli/cli/auth.py` — Updated `_browser_login()` to derive `expires_at` from the token's embedded expiry and reject already-expired callback tokens; updated `flair auth status` to check local `exp` first (zero backend traffic if expired), verify live against existing `GET /auth/identities` (5s timeout, zero new endpoints), clear stale sessions + exit `2` on `401` or local expiry, and fall back gracefully when offline or with `--offline`; HTML-escaped `CallbackHandler._send_response` to prevent reflected XSS.
- `flair_cli/cli/utils/errors.py` — Updated `handle_cli_exception()` to clear stale `session.json` on HTTP `401` (preserving valid sessions on HTTP `403`).
- `../flairhub-backend/config.ts` & `../flairhub-backend/.env.example` — Centralized `auth.sessionExpirySeconds: 1800` (30 minutes) and documented `SESSION_JWT_EXPIRES_IN_SECONDS=1800`.
- `../flairhub-backend/src/controllers/auth.controller.ts` — Added `resolveSessionExpirySeconds()` (safe positive finite env validation) and `issueSessionToken()` (pinned `HS256`, exact `exp`-derived `expiresAt`), returning additive `expiresAt` in wallet, SIWS, and Google sign-in responses.
- `../flairhub-backend/src/lib/auth/identity/index.ts` — Removed redundant duplicate `findMany` query in `listIdentitiesForUser()` to keep `GET /auth/identities` lightweight.
- `GLOSSARY.md`, `../flairhub-backend/GLOSSARY.md`, `README.md`, `docs/adr/0005-authoritative-session-expiry-and-status-verification.md`, and `../flairhub-backend/docs/adr/0003-authoritative-session-expiry-and-status-contract.md` — Documented domain terms (**Auth Session**, **Session Token**, **Sign-In Challenge**), ADRs, and updated CLI usage docs.

**Approach rationale:** Deriving expiry directly from the signed token (`exp`) eliminates client/backend drift with zero per-transaction overhead and zero new backend endpoints, while reusing `GET /auth/identities` exclusively inside `flair auth status` and clearing `session.json` on HTTP `401` keeps status accurate even across secret rotations.

**Alternatives considered:**
- Adding a dedicated `GET /auth/status` backend endpoint — rejected to keep the backend surface lightweight since JWT `exp` + existing `GET /auth/identities` already provide full accuracy.
- Per-transaction backend token introspection — rejected due to unnecessary backend latency and DB load on every CLI command.

## Regression Test

**Test files:**
- `tests/test_auth_session_expiry.py` (11 tests)
- `../flairhub-backend/test/auth-session-expiry.test.ts` (4 tests)

**What they verify:**
- Local JWT `exp` and `universal` wallet `Expiration Time` override stale local `expires_at` (including 10s skew buffer).
- `flair auth login` records exact JWT `exp`, rejects already-expired callback tokens, and falls back to 30 minutes for opaque tokens.
- `flair auth status` skips backend calls when locally expired (exit 2), clears session on `401` (exit 2), and degrades gracefully offline / with `--offline` (exit 0).
- HTTP `401` clears `session.json` while HTTP `403` preserves it.
- Callback HTML escapes untrusted error payloads.
- Backend `config.auth.sessionExpirySeconds === 1800`, `resolveSessionExpirySeconds` rejects invalid env values, `issueSessionToken` emits HS256 JWT with matching ISO `expiresAt`, and `.env.example` documents `SESSION_JWT_EXPIRES_IN_SECONDS=1800`.

**Run commands:**
- `.\.venv\Scripts\python.exe -m pytest tests/test_auth_session_expiry.py -q`
- `npx tsx --test test/auth-session-expiry.test.ts` (from `flairhub-backend`)

## Affected Files

| File | Change |
|------|--------|
| `flair_cli/core/session.py` | Authoritative JWT/`universal` expiry extraction, 10s skew buffer, `load_session` enforcement, `0o600` save |
| `flair_cli/core/config.py` | Canonical `DEFAULT_SESSION_TIMEOUT_MINUTES = 30` fallback + backwards-compatible hours helper |
| `flair_cli/cli/config.py` | Expose `session_timeout_minutes` fallback + legacy `--session-timeout-hours` alias & validation |
| `flair_cli/cli/auth.py` | Derive login expiry from token, reject expired callbacks, live `status` verification + `--offline`, HTML escape |
| `flair_cli/cli/utils/errors.py` | Clear stale `session.json` on HTTP `401` only (preserve on `403`) |
| `tests/test_auth_session_expiry.py` | 11 CLI regression tests |
| `GLOSSARY.md` | Added Auth Session, Session Token, Sign-In Challenge |
| `README.md` | Documented authoritative `exp`, `--offline`, and 30-minute fallback |
| `docs/adr/0005-authoritative-session-expiry-and-status-verification.md` | CLI architecture decision record |
| `../flairhub-backend/config.ts` | Centralized `auth.sessionExpirySeconds: 1800` |
| `../flairhub-backend/.env.example` | Documented `SESSION_JWT_EXPIRES_IN_SECONDS=1800` |
| `../flairhub-backend/src/controllers/auth.controller.ts` | Safe env validation + `issueSessionToken()` with HS256 & additive `expiresAt` |
| `../flairhub-backend/src/lib/auth/identity/index.ts` | Removed redundant duplicate `findMany` in `listIdentitiesForUser()` |
| `../flairhub-backend/test/auth-session-expiry.test.ts` | 4 backend regression tests |
| `../flairhub-backend/GLOSSARY.md` | Added Auth Session, Session Token, Sign-In Challenge |
| `../flairhub-backend/docs/adr/0003-authoritative-session-expiry-and-status-contract.md` | Backend architecture decision record |

## Verification

**Automated:**
- [x] CLI regression tests pass (`11 passed` in `tests/test_auth_session_expiry.py`)
- [x] Backend regression tests pass (`4 passed` in `flairhub-backend/test/auth-session-expiry.test.ts`)
- [x] CLI auth/config/errors suite passes (`29 passed`, 0 warnings)
- [x] Full CLI test suite (`-m "not crypto"`): `131 passed, 16 skipped` (only sandbox `~/.keras` permission error in `test_multi_actor_workflow.py`, re-verified with temp `KERAS_HOME`)
- [x] Backend TypeScript build passes (`npm run build` / `tsc` exit 0)

**Manual verification:**
- Verified `git status` across both repositories and confirmed zero new backend endpoints were introduced.

## Prevention

**Recommendations to avoid similar bugs:**
- Always treat cryptographic token claims (`exp`) as the single source of truth for session lifetime on clients.
- Clear cached credentials automatically on HTTP `401` (never on `403`).
- Validate numeric security environment variables (`SESSION_JWT_EXPIRES_IN_SECONDS`) for finiteness and positive bounds before passing to `jwt.sign`.

## Related

- `GLOSSARY.md` & `../flairhub-backend/GLOSSARY.md` (Auth Session, Session Token, Sign-In Challenge)
- `docs/adr/0005-authoritative-session-expiry-and-status-verification.md`
- `../flairhub-backend/docs/adr/0003-authoritative-session-expiry-and-status-contract.md`
