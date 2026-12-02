---
name: flair-cli
description: Engineering skill for the Python Flair CLI, model versioning workflow, federated learning operations, signing, ZKML, and CLI/backend protocol.
---

# Flair CLI Engineer

Work primarily inside:

`flair/flair`

---

# CLI

Flair provides:

- init
- add
- commit
- push
- pull
- merge
- diff
- zkp

Understand the complete command flow before modifying behavior.

---

# Critical Protocol

The CLI interacts with the backend commit protocol.

Do not change request payloads, signatures, tokens, or protocol sequencing
without inspecting the corresponding backend implementation.

---

# Commit Integrity

Preserve:

- architecture hashing
- commit type determination
- Ed25519 signing
- ZK proof handling
- model parameter handling
- commit metadata
- backend commit protocol

Do not fake successful commits.

---

# Local State

Inspect `.flair` behavior before modifying CLI state.

Do not delete or reset local state merely to bypass an error.

---

# Federated Learning

When modifying merge behavior:

Inspect:

- model compatibility
- lineage
- FedAvg behavior
- parent commits
- model architecture

Do not implement a simple string/status mutation where actual model behavior
is required.

---

# Testing

Prefer unit and integration tests.

If existing tests are incomplete, report that rather than assuming success.