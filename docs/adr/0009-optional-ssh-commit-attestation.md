# ADR 0009: Optional SSH Commit Signing with Session-Attested Fallback

## Status
Accepted (paired with `flairhub-backend` [ADR 0007](../../../flairhub-backend/docs/adr/0007-optional-ssh-commit-attestation.md))

## Context
Previously, `flair push` and `flair seqpush` failed immediately unless the user had an Ed25519 **SSH Auth Key** both registered on FlairHub and loaded locally, and `flairhub-backend` rejected any commit finalization payload lacking `commitSignature` and `sshKeyFingerprint`. This prevented **Local Credential** (username/password), OAuth, and Wallet users from completing the full `init -> add -> params -> zkp -> commit -> push` workflow without first provisioning SSH keys.

## Decisions

1. **Sign-When-Available, Session-Attested Fallback in `flair push` and `flair seqpush`**:
   - Before finalizing commits, the CLI checks whether the user has a locally available **SSH Auth Key** matching a registered key on FlairHub (`GET /api/user/keys`).
   - If a matching SSH Auth Key is found, the CLI signs every canonical commit envelope with Ed25519 and sends `commitSignature` and `sshKeyFingerprint` exactly as before (`Commit Attestation: SSH`).
   - If no matching SSH Auth Key is registered or available locally, the CLI prints a concise notice and omits `commitSignature` and `sshKeyFingerprint`, letting the verified Bearer **Session Token** + `initiateToken` + upload receipt JWTs attest commit authorship (`Commit Attestation: SESSION`).

2. **Strict Verification Whenever Signature Fields Are Present**:
   - The backend never silently downgrades a malformed, partial, or invalid signature to `SESSION`. If either `commitSignature` or `sshKeyFingerprint` is provided, both are required and Ed25519 verification must pass (`403` on mismatch).

3. **Separate Attestation Provenance from ZKML Verification**:
   - `flairhub-backend` records `attestationMethod` (`"SSH"` | `"SESSION"`) and `signingKeyFingerprint` on `Commit`, leaving `Commit.verified` strictly for ZKML proof verification.

## Considered Options
- **Mandatory SSH key setup for Local Credential users**: Rejected because Local Credential authentication must serve as a complete standalone pathway for all CLI functions without requiring SSH key management.
- **Restricting session-attested pushes strictly to `authMethod === "password"`**: Rejected so OAuth and Wallet users also enjoy the same frictionless push pathway while SSH-equipped users automatically retain cryptographic signing.

## Consequences
- Users authenticated via any FlairHub pathway can push commits end-to-end immediately with zero SSH configuration.
- Users who configure an **SSH Auth Key** continue getting cryptographic Ed25519 commit signing automatically.
- UI and audit consumers can distinguish `SSH`-signed commits from `SESSION`-attested commits via `Commit.attestationMethod`.
