from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any, Callable

from .artifact_codec import (
    ARTIFACT_ENCODING_DELTA,
    ARTIFACT_ENCODING_FULL,
    compute_file_sha256,
    decompress_artifact_to_path,
    validate_artifact_encoding,
)
from .canonical_tensor_hash import compute_reconstructed_param_hash
from .local_commits import _get_commit_by_hash
from .param_io import _load_numpy_params, _load_pytorch_params


def _load_params_with_codec(
    file_path: Path,
    framework: str,
    codec: str | None = None,
    warn: Callable[[str], None] | None = None,
):
    """Load parameters from a raw or losslessly compressed artifact file."""
    load_fn = _load_pytorch_params if framework == "pytorch" else _load_numpy_params

    if not codec or codec.strip().lower() == "none":
        return load_fn(file_path, warn=warn)

    # Derive inner extension (e.g., delta.pt.zst -> .pt, params.npz.zz -> .npz).
    inner_name = file_path.stem
    inner_suffix = Path(inner_name).suffix or (".pt" if framework == "pytorch" else ".npz")
    with tempfile.TemporaryDirectory() as tmp_dir:
        raw_path = Path(tmp_dir) / f"decoded{inner_suffix}"
        try:
            decompress_artifact_to_path(file_path, raw_path, codec)
        except Exception as exc:
            if warn:
                warn(f"Failed to decompress artifact {file_path} with codec '{codec}': {exc}")
            return None
        return load_fn(raw_path, warn=warn)


def _load_checkpoint_params(
    checkpoint_data: dict[str, Any],
    checkpoint_dir: Path,
    framework: str,
    warn: Callable[[str], None] | None = None,
):
    """Load full checkpoint parameters, preferring local raw file and falling back to compressed."""
    params_info = checkpoint_data.get("params")
    if not params_info or not isinstance(params_info, dict):
        if warn:
            warn("CHECKPOINT has no params")
        return None

    raw_name = params_info.get("file")
    if raw_name:
        raw_path = checkpoint_dir / raw_name
        if raw_path.exists():
            return _load_params_with_codec(raw_path, framework, codec=None, warn=warn)

    compressed = params_info.get("compressed")
    if isinstance(compressed, dict) and compressed.get("file"):
        comp_path = checkpoint_dir / compressed["file"]
        if comp_path.exists():
            codec = compressed.get("codec") or checkpoint_data.get("codec")
            return _load_params_with_codec(comp_path, framework, codec=codec, warn=warn)

    if warn:
        warn(f"CHECKPOINT params file not found in {checkpoint_dir}")
    return None


def _apply_delta(base_params: dict[str, Any], delta_params: dict[str, Any]) -> dict[str, Any]:
    """Apply a parent-chained delta mapping to base parameters without mutating inputs."""
    updated = dict(base_params)
    for key, delta_val in delta_params.items():
        if key in updated:
            updated[key] = updated[key] + delta_val
        else:
            updated[key] = delta_val
    return updated


def _reconstruct_params_from_checkpoint(
    target_commit_hash: str,
    framework: str,
    info: Callable[[str], None] | None = None,
    warn: Callable[[str], None] | None = None,
    include_checkpoint_hash: bool = False,
):
    """Reconstruct parameters by traversing back to CHECKPOINT and replaying deltas."""
    if info:
        info("Reconstructing parameters from checkpoint...")

    current_hash = target_commit_hash
    checkpoint_hash = None
    traversal_stack: list[tuple[str, dict]] = []

    while current_hash and current_hash != "_GENESIS_COMMIT_":
        commit_result = _get_commit_by_hash(current_hash)
        if not commit_result:
            if warn:
                warn(f"Commit {current_hash[:16]}... not found during traversal")
            break

        commit_data, _ = commit_result
        traversal_stack.append((current_hash, commit_data))

        if commit_data.get("commitType") == "CHECKPOINT":
            checkpoint_hash = current_hash
            break

        current_hash = commit_data.get("previousCommitHash")

    if not checkpoint_hash:
        if warn:
            warn("Could not find CHECKPOINT commit")
        return None

    if info:
        info(f"Found CHECKPOINT at: {checkpoint_hash[:16]}...")

    checkpoint_commit_result = _get_commit_by_hash(checkpoint_hash)
    if not checkpoint_commit_result:
        if warn:
            warn("Could not load CHECKPOINT commit")
        return None

    checkpoint_data, checkpoint_dir = checkpoint_commit_result
    current_params = _load_checkpoint_params(checkpoint_data, checkpoint_dir, framework, warn=warn)
    if current_params is None:
        return None

    if info:
        info("Loaded CHECKPOINT params")

    traversal_stack.reverse()

    for commit_hash, commit_data in traversal_stack[1:]:
        delta_info = commit_data.get("deltaParams")
        if not delta_info or not delta_info.get("file"):
            if warn:
                warn(f"No delta found for {commit_hash[:16]}..., cannot reconstruct")
            return None

        commit_result = _get_commit_by_hash(commit_hash)
        if not commit_result:
            continue

        _, commit_dir = commit_result
        delta_file = commit_dir / ".delta_params" / delta_info["file"]

        if not delta_file.exists():
            if warn:
                warn(f"Delta file not found: {delta_file}")
            return None

        delta_codec = delta_info.get("codec") or commit_data.get("codec")
        delta_params = _load_params_with_codec(delta_file, framework, codec=delta_codec, warn=warn)
        if delta_params is None:
            return None

        current_params = _apply_delta(current_params, delta_params)

        if info:
            info(f"Applied delta from {commit_hash[:16]}...")

    if info:
        info("✓ Parameters reconstructed from CHECKPOINT")

    if include_checkpoint_hash:
        return current_params, checkpoint_hash
    return current_params


def reconstruct_and_verify_chain(
    chain_entries: list[tuple[dict[str, Any], Path]],
    framework: str,
    info: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Reconstruct full weights from an ordered ``[CHECKPOINT, DELTA, ...]`` artifact list.

    Enforces ADR 0011 invariants:
    - Strict ``artifactEncoding`` validation (``FULL_PARAMETERS`` | ``DELTA`` only).
    - Verifies ``paramHash`` against exact downloaded bytes before decompression.
    - Decompresses each artifact using its declared ``codec``.
    - Replays deltas chronologically and verifies ``reconstructedParamHash`` at every commit
      where it is declared (both intermediate and final).

    Raises ``ValueError`` / ``RuntimeError`` on any validation, hash, or decoding failure.
    """
    if not chain_entries:
        raise ValueError("Commit chain is empty; nothing to reconstruct.")

    current_params: dict[str, Any] | None = None

    for idx, (commit_meta, artifact_path) in enumerate(chain_entries):
        commit_hash = str(commit_meta.get("commitHash") or f"index-{idx}")
        short_hash = commit_hash[:12]
        encoding = validate_artifact_encoding(commit_meta)

        if not artifact_path.exists():
            raise ValueError(f"Artifact missing for commit {short_hash}: {artifact_path}")

        expected_param_hash = commit_meta.get("paramHash")
        if expected_param_hash:
            actual_param_hash = compute_file_sha256(artifact_path)
            if actual_param_hash != expected_param_hash:
                raise ValueError(
                    f"Artifact integrity check failed for commit {short_hash}: "
                    f"expected paramHash {expected_param_hash[:16]}..., got {actual_param_hash[:16]}..."
                )

        codec = commit_meta.get("codec")
        if idx == 0:
            if encoding != ARTIFACT_ENCODING_FULL:
                raise ValueError(
                    f"Chain root commit {short_hash} must have artifactEncoding='FULL_PARAMETERS', "
                    f"got {encoding!r}."
                )
            loaded = _load_params_with_codec(artifact_path, framework, codec=codec)
            if loaded is None:
                raise ValueError(f"Failed to decode checkpoint artifact for commit {short_hash}.")
            current_params = loaded
            if info:
                info(f"Loaded checkpoint {short_hash}...")
        else:
            if encoding != ARTIFACT_ENCODING_DELTA:
                raise ValueError(
                    f"Descendant commit {short_hash} must have artifactEncoding='DELTA', "
                    f"got {encoding!r}."
                )
            delta_params = _load_params_with_codec(artifact_path, framework, codec=codec)
            if delta_params is None:
                raise ValueError(f"Failed to decode delta artifact for commit {short_hash}.")
            assert current_params is not None
            current_params = _apply_delta(current_params, delta_params)
            if info:
                info(f"Applied delta {idx}/{len(chain_entries) - 1} ({short_hash}...)")

        expected_reconstructed_hash = commit_meta.get("reconstructedParamHash")
        if expected_reconstructed_hash:
            actual_reconstructed_hash = compute_reconstructed_param_hash(current_params)
            if actual_reconstructed_hash != expected_reconstructed_hash:
                raise ValueError(
                    f"Reconstructed state hash mismatch at commit {short_hash}: "
                    f"expected {expected_reconstructed_hash[:16]}..., "
                    f"got {actual_reconstructed_hash[:16]}..."
                )

    assert current_params is not None
    return current_params


def _collect_lineage_for_reconstruction(target_commit_hash: str) -> list[tuple[dict[str, Any], Path]]:
    """Collect commits from earliest reachable ancestor to target (oldest first)."""
    chain: list[tuple[dict[str, Any], Path]] = []
    current: str | None = target_commit_hash
    visited: set[str] = set()
    while current and current != "_GENESIS_COMMIT_":
        if current in visited:
            raise ValueError(f"Cycle detected in commit history at {current[:16]}...")
        visited.add(current)
        result = _get_commit_by_hash(current)
        if not result:
            raise ValueError(f"Missing ancestor commit {current[:16]}... required for reconstruction.")
        c_data, c_dir = result
        chain.append((c_data, c_dir))
        current = c_data.get("previousCommitHash")
    chain.reverse()
    return chain


def _infer_framework_for_reconstruction(commit_data: dict[str, Any], commit_dir: Path) -> str:
    params_info = commit_data.get("params") or {}
    fw = params_info.get("framework") or commit_data.get("architecture")
    if fw:
        fw_lower = str(fw).lower()
        if fw_lower in ("pytorch", "torch"):
            return "pytorch"
        if fw_lower in ("numpy", "tensorflow", "onnx"):
            return "numpy"
    raw_file = params_info.get("file")
    if raw_file and Path(raw_file).suffix.lower() in (".pt", ".pth"):
        return "pytorch"
    if list(commit_dir.rglob("*.pt*")):
        return "pytorch"
    return "numpy"


def reconstruct_verified_weights_to_file(
    commit_data: dict[str, Any],
    commit_dir: Path,
    tmp_dir: Path,
) -> tuple[Path, str]:
    """Reconstruct commit weights from nearest CHECKPOINT, verify hashes, and write to ``tmp_dir``.

    Shared by non-eval commands (``merge branch``, ``audit --reproduce``, ``bisect run``) and
    ``flair eval`` so core commands never depend on ``eval_cmd.py``.
    """
    from .artifact_codec import select_upload_artifact
    from .chain_hash import resolve_commit_artifact_hash
    from .param_io import _save_numpy_params, _save_pytorch_params

    lineage = _collect_lineage_for_reconstruction(str(commit_data["commitHash"]))
    checkpoint_idx = None
    for idx in range(len(lineage) - 1, -1, -1):
        if lineage[idx][0].get("commitType") == "CHECKPOINT":
            checkpoint_idx = idx
            break
    if checkpoint_idx is None:
        raise ValueError("No ancestor CHECKPOINT commit found for parameter reconstruction.")

    chain_entries: list[tuple[dict[str, Any], Path]] = []
    for entry_data, entry_dir in lineage[checkpoint_idx:]:
        selected = select_upload_artifact(entry_data, entry_dir)
        if selected is None:
            raise ValueError(f"Artifact missing for commit {str(entry_data.get('commitHash'))[:16]}...")
        artifact_path, _ = selected
        meta = dict(entry_data)
        expected_hash = resolve_commit_artifact_hash(entry_data)
        if expected_hash:
            meta["paramHash"] = expected_hash
        chain_entries.append((meta, artifact_path))

    framework = _infer_framework_for_reconstruction(commit_data, commit_dir)
    params = reconstruct_and_verify_chain(chain_entries, framework=framework)

    if framework == "pytorch":
        model_path = tmp_dir / "reconstructed_model.pt"
        if not _save_pytorch_params(params, model_path):
            raise RuntimeError("Failed to serialize reconstructed PyTorch weights.")
    else:
        model_path = tmp_dir / "reconstructed_model.npz"
        if not _save_numpy_params(params, model_path):
            raise RuntimeError("Failed to serialize reconstructed NumPy weights.")

    return model_path, framework
