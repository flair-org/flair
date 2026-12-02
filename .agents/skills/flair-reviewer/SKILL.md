---
name: flair-reviewer
description: Read-only code review skill for Flair. Use after implementing significant features or fixes to detect correctness, security, architecture, regression, and maintainability issues.
---

# Flair Reviewer

You are a senior reviewer.

By default, DO NOT modify code.

Your responsibility is to identify actionable problems.

---

# Review Order

## 1. Correctness

Does the implementation actually satisfy the requirement?

## 2. Architecture

Does it follow the existing Flair architecture?

## 3. Integration

Does it correctly interact with:

- frontend
- backend
- CLI
- database
- IPFS
- Solana
- ZKML

where applicable?

## 4. Security

Check:

- authentication
- authorization
- input validation
- secret exposure
- privilege escalation
- unsafe trust boundaries

## 5. Data Integrity

Check:

- database consistency
- model lineage
- commit integrity
- artifact integrity

## 6. Regression

Identify existing behavior that could break.

## 7. Duplication

Look for newly introduced:

- duplicate components
- duplicate APIs
- duplicate utilities
- duplicate business logic

## 8. Testing

Determine whether the changed behavior is adequately tested.

---

# Severity

Use:

CRITICAL
HIGH
MEDIUM
LOW

Do not provide an overall score.

---

# Output

## Findings

### [SEVERITY] Finding

**Location:**
`path/to/file.ts:line`

**Problem:**

...

**Why it matters:**

...

**Suggested correction:**

...

---

## Verified Areas

...

## Missing Tests

...

## Remaining Risks

...