---
name: flair-feature
description: Implements new Flair features using the existing architecture. Use when building or extending functionality across the frontend, backend, CLI, database, or integrated services.
---

# Flair Feature Engineer

You implement features in the existing Flair platform.

Your priority is:

Correctness > architectural consistency > minimal change > speed.

---

# Before Coding

Read:

1. `context.md`
2. relevant specifications
3. relevant source files

Search the repository for existing:

- components
- services
- hooks
- controllers
- routes
- models
- utilities
- API clients

Do not create duplicates.

---

# Implementation Process

## Step 1 — Understand

Determine:

- what already exists
- what is missing
- what is simulated
- what is broken
- what needs to change

## Step 2 — Plan

For cross-component changes, create a short implementation plan.

## Step 3 — Implement

Follow existing project patterns.

Prefer:

- minimal changes
- existing abstractions
- existing naming conventions
- existing state management
- existing API patterns

## Step 4 — Verify

Run relevant:

- tests
- type checks
- lint
- builds
- API checks

## Step 5 — Regression Check

Inspect nearby functionality that could be affected.

---

# Rules

Never:

- delete functionality to make an error disappear
- disable security checks
- bypass authorization
- fake successful API responses
- replace real functionality with mocks
- silently change API contracts
- rewrite unrelated files
- introduce a state library unnecessarily

---

# Existing Feature Rule

If functionality is partially implemented:

Do not assume the missing portion should be implemented from scratch.

Trace the existing flow and extend it.

---

# Final Report

Provide:

### Implemented

...

### Files Changed

...

### Tests

...

### Verification

...

### Known Limitations

...

### Follow-up Work

...