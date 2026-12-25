"""Deterministic dataset manifest and SHA-256 root hash computation.

Produces a manifest listing every file (sorted POSIX relative path) and its SHA-256
digest, plus a single root hash over the canonical manifest. Never copies or uploads data.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .artifact_codec import compute_file_sha256


def compute_dataset_fingerprint(dataset_path: Path) -> dict[str, Any]:
    """Compute a deterministic file manifest and root SHA-256 for a file or directory."""
    resolved = dataset_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(f"Dataset path not found: {dataset_path}")

    entries: list[dict[str, Any]] = []
    if resolved.is_file():
        digest = compute_file_sha256(resolved)
        entries.append(
            {
                "path": resolved.name,
                "sha256": digest,
                "size": resolved.stat().st_size,
            }
        )
    elif resolved.is_dir():
        files = sorted(
            (p for p in resolved.rglob("*") if p.is_file()),
            key=lambda p: p.relative_to(resolved).as_posix().encode("utf-8"),
        )
        for file_path in files:
            entries.append(
                {
                    "path": file_path.relative_to(resolved).as_posix(),
                    "sha256": compute_file_sha256(file_path),
                    "size": file_path.stat().st_size,
                }
            )
    else:
        raise ValueError(f"Unsupported dataset path type: {dataset_path}")

    canonical_bytes = json.dumps(entries, separators=(",", ":"), sort_keys=True).encode("utf-8")
    root_hash = hashlib.sha256(canonical_bytes).hexdigest()

    return {
        "version": 1,
        "rootHash": root_hash,
        "fileCount": len(entries),
        "totalBytes": sum(item["size"] for item in entries),
        "files": entries,
    }
