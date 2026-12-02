# ADR 0005: Authoritative Session Expiry, Zero-Overhead Transaction Validation, and Lightweight Status Verification

## Status
Accepted

## Context
Previously, `flair auth login` ignored the expiration embedded in the Session Token returned by FlairHub and stamped an independent local `expires_at` (`now + session_timeout_hours`, defaulting to 7 days). Meanwhile, `load_session()` only checked that local timestamp, `flair auth status` never checked token validity against the backend, and HTTP `401` responses did not clear the stale local session file. As a result, a CLI session could report `Logged in` while `flairhub-backend` rejected the token with `401 Unauthorized` (for example, when the frontend forwarded a previously cached JWT, when backend `SESSION_JWT_EXPIRES_IN_SECONDS` differed from CLI config, or when signing keys rotated).

## Decisions

1. **Embedded Token Expiry as Single Source of Truth**:
   - The CLI derives `expires_at` directly from the Session Token's embedded expiration (`exp` for JWTs; `Expiration Time` for `universal` signed wallet tokens) on login and validates it on every `load_session()` with a 10-second clock-skew buffer (matching `flair_frontend`).
   - `session_timeout_minutes` (canonical default: `30` minutes, matching the backend's `1800`s OWASP/NIST-aligned default; legacy `session_timeout_hours` preserved for backwards compatibility) is used **strictly as a fallback** for opaque tokens without an embedded expiration, never overriding a JWT `exp`.
   - Login callbacks that return an already-expired token are rejected instead of being saved.

2. **Zero Per-Transaction Backend Overhead**:
   - Normal CLI commands (`basemodel`, `push`, `pull`, `init`, `branch`, etc.) make **no extra auth verification round-trips**. Local `exp` validation fails fast offline when expired; if the backend still responds with HTTP `401` (e.g. secret rotation or clock drift), `handle_cli_exception()` clears the stale local `session.json` automatically (never clearing on `403` RBAC denials) so plain `flair auth login` works immediately without `--force`.

3. **Zero-New-Endpoint Live Verification in `flair auth status`**:
   - `flair auth status` checks local `exp` first (zero backend calls when already expired).
   - When locally valid and `--offline` is not set, it verifies against the existing authenticated `GET /auth/identities` endpoint with a short timeout (5 seconds).
   - On HTTP `401`, it clears the stale `session.json` and exits with code `2`. On network/timeout errors or `--offline`, it falls back gracefully to local token status with a warning and exits `0`.

## Considered Options
- **Dedicated `GET /auth/status` backend endpoint**: Rejected to keep the backend surface lightweight and avoid adding another endpoint when JWT `exp` + existing `GET /auth/identities` already provide full accuracy.
- **Stateful server-side session store / per-transaction introspection**: Rejected because it adds database and network latency to every CLI command.

## Consequences
- CLI and backend expiry views cannot diverge for JWT or `universal` tokens.
- Short-lived 30-minute sessions tighten security posture; until a refresh-token flow is added, users re-authenticate after 30 minutes.
- Zero additional load is placed on `flairhub-backend` during normal CLI transactions.
