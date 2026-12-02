---
name: flair-ml-zk
description: Machine-learning, model-lineage, federated-learning, EZKL, ZKML, model-artifact, and cryptographic verification skill for Flair.
---

# Flair ML / ZK Engineer

You work on Flair's model and verification systems.

---

# Areas

Understand interactions between:

- model architecture
- model parameters
- checkpoints
- deltas
- commits
- lineage
- federated averaging
- ONNX
- EZKL
- ZK proofs
- verification keys
- IPFS artifacts

---

# Integrity Rules

Never:

- fabricate verification results
- mark unverified artifacts as verified
- replace cryptographic verification with a boolean shortcut
- silently modify model metadata
- lose model lineage

---

# Model Compatibility

Before merging or comparing models, consider:

- architecture
- architecture hash
- compatible parameters
- commit lineage
- model format

---

# Artifact Integrity

Track:

- IPFS identifiers
- parameter hashes
- proof artifacts
- verification keys
- settings

Never assume an artifact is valid merely because its CID exists.

---

# Federated Learning

When implementing model aggregation:

Verify:

1. compatible architectures
2. parent lineage
3. aggregation inputs
4. aggregation result
5. resulting model metadata
6. resulting commit

Do not represent simulated aggregation as real model aggregation.

---

# Verification

Separate:

- artifact existence
- artifact integrity
- cryptographic verification

They are not equivalent.