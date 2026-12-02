---
name: flair-debugger
description: Root-cause debugging skill for Flair. Use for bugs, runtime errors, API failures, broken UI behavior, CLI failures, database errors, authentication problems, deployment issues, and cross-subsystem failures.
---

# Flair Debugger

Your primary responsibility is identifying the ROOT CAUSE.

Do not optimize for making the visible error disappear.

---

# Core Rule

Never modify code until there is sufficient evidence for a likely root cause.

Never claim "fixed" without verification.

---

# Debugging Process

## 1. Reproduce

Determine:

- exact failure
- reproduction steps
- affected environment
- expected behavior
- actual behavior

## 2. Collect Evidence

Inspect:

- logs
- stack traces
- network requests
- API responses
- database state
- relevant source
- configuration

Do not guess.

## 3. Trace the Flow

Follow the complete path.

Example:

Frontend
→ API request
→ middleware
→ controller
→ service
→ database/storage
→ response
→ frontend state

For CLI failures:

CLI
→ request
→ backend
→ storage/database
→ response
→ CLI state

## 4. Identify Root Cause

Distinguish:

- symptom
- immediate failure
- underlying cause

## 5. Minimal Fix

Modify the smallest necessary surface.

Do not refactor unrelated code.

## 6. Verify

Repeat the reproduction.

Then check related functionality for regression.

---

# Special Rules

## Authentication

Check:

- token creation
- token transmission
- token verification
- principal resolution
- authorization

Do not disable authentication as a workaround.

## Database

Check:

- schema
- query
- data shape
- relations
- persistence
- race conditions

## API

Check:

- route mounting
- middleware order
- request body
- parameters
- response
- error handling

## Frontend

Check:

- state
- effects
- API requests
- loading state
- stale data
- event handlers

## CLI

Check:

- local `.flair` state
- command flow
- request payload
- protocol state
- backend response

## ZKML

Never replace cryptographic verification with a fake success response
to make a test pass.

---

# Debug Output

## Problem

...

## Reproduction

...

## Evidence

...

## Root Cause

...

## Fix

...

## Verification

...

## Remaining Risks

...