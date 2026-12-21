"""Versioned lossless parameter-artifact compression, metadata, and upload selection (ADR 0011).

Supports:
- ``zstd`` (preferred default when ``zstandard`` is installed)
- ``deflate`` (stdlib ``zlib`` compatibility fallback)

Separates ``commitType`` (CHECKPOINT | DELTA) from mandatory ``artifactEncoding``
(FULL_PARAMETERS | DELTA).
"""
from __future__ import annotations

import hashlib
import zlib
from pathlib import Path
from typing import Any, Callable

ARTIFACT_FORMAT_VERSION = 1
DEFAULT_CODEC = "zstd"
FALLBACK_CODEC = "deflate"
COMPRESSION_MODE_LOSSLESS = "lossless"
DELTA_ENCODING_DENSE = "dense"

ARTIFACT_ENCODING_FULL = "FULL_PARAMETERS"
ARTIFACT_ENCODING_DELTA = "DELTA"
VALID_ARTIFACT_ENCODINGS = (ARTIFACT_ENCODING_FULL, ARTIFACT_ENCODING_DELTA)
SUPPORTED_CODECS = (DEFAULT_CODEC, FALLBACK_CODEC)

ARTIFACT_EXT_BY_CODEC: dict[str, str] = {
    "zstd": ".zst",
    "deflate": ".zz",
}


def is_zstd_available() -> bool:
    try:
        import zstandard  # noqa: F401
        return True
    except ImportError:
        return False


def select_default_codec(
    preferred: str | None = None,
    warn: Callable[[str], None] | None = None,
) -> str:
    """Select the active lossless codec."""
    if preferred is not None:
        normalized = preferred.strip().lower()
        if normalized not in SUPPORTED_CODECS:
            raise ValueError(f"Unsupported codec '{preferred}'. Supported codecs: {', '.join(SUPPORTED_CODECS)}")
        if normalized == "zstd" and not is_zstd_available():
            raise RuntimeError("Codec 'zstd' was requested, but package 'zstandard' is not installed.")
        return normalized

    if is_zstd_available():
        return DEFAULT_CODEC

    if warn:
        warn("Package 'zstandard' is not installed; falling back to lossless 'deflate' compression.")
    return FALLBACK_CODEC


def compute_file_sha256(file_path: Path) -> str:
    """Compute SHA-256 hex digest of a file on disk."""
    sha256 = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            sha256.update(chunk)
    return sha256.hexdigest()


def compress_bytes(data: bytes, codec: str | None = None) -> tuple[bytes, str]:
    """Compress raw bytes losslessly and return ``(compressed_bytes, codec_used)``."""
    active_codec = select_default_codec(preferred=codec)
    if active_codec == "zstd":
        import zstandard as zstd

        compressor = zstd.ZstdCompressor(level=3)
        return compressor.compress(data), "zstd"
    if active_codec == "deflate":
        return zlib.compress(data, level=6), "deflate"
    raise ValueError(f"Unsupported codec: {active_codec}")


def decompress_bytes(data: bytes, codec: str) -> bytes:
    """Decompress losslessly compressed bytes using the declared codec."""
    normalized = (codec or "").strip().lower()
    if normalized == "zstd":
        try:
            import zstandard as zstd
        except ImportError as exc:
            raise RuntimeError(
                "Artifact uses 'zstd' compression, but package 'zstandard' is not installed. "
                "Install it with: pip install zstandard"
            ) from exc
        decompressor = zstd.ZstdDecompressor()
        return decompressor.decompress(data)
    if normalized == "deflate":
        return zlib.decompress(data)
    raise ValueError(f"Unsupported compression codec: '{codec}'")


def artifact_extension_for_codec(codec: str) -> str:
    normalized = (codec or "").strip().lower()
    if normalized not in ARTIFACT_EXT_BY_CODEC:
        raise ValueError(f"Unsupported compression codec: '{codec}'")
    return ARTIFACT_EXT_BY_CODEC[normalized]


def compress_artifact_file(
    input_path: Path,
    output_dir: Path,
    *,
    artifact_encoding: str,
    parameter_dtype: str,
    codec: str | None = None,
    warn: Callable[[str], None] | None = None,
    base_name: str | None = None,
) -> dict[str, Any]:
    """Losslessly compress a serialized tensor file into ``output_dir`` and return artifact metadata."""
    if artifact_encoding not in VALID_ARTIFACT_ENCODINGS:
        raise ValueError(
            f"Invalid artifactEncoding '{artifact_encoding}'. Expected one of {VALID_ARTIFACT_ENCODINGS}."
        )

    active_codec = select_default_codec(preferred=codec, warn=warn)
    ext = artifact_extension_for_codec(active_codec)
    raw_bytes = input_path.read_bytes()
    compressed_bytes, used_codec = compress_bytes(raw_bytes, codec=active_codec)

    output_dir.mkdir(parents=True, exist_ok=True)
    stem_name = base_name or input_path.name
    output_path = output_dir / f"{stem_name}{ext}"
    output_path.write_bytes(compressed_bytes)

    artifact_hash = hashlib.sha256(compressed_bytes).hexdigest()
    return {
        "file": output_path.name,
        "hash": artifact_hash,
        "codec": used_codec,
        "compressionMode": COMPRESSION_MODE_LOSSLESS,
        "deltaEncoding": DELTA_ENCODING_DENSE,
        "artifactEncoding": artifact_encoding,
        "artifactFormatVersion": ARTIFACT_FORMAT_VERSION,
        "parameterDtype": parameter_dtype,
        "originalSize": len(raw_bytes),
        "compressedSize": len(compressed_bytes),
        "reconstructionExact": True,
    }


def decompress_artifact_to_path(compressed_path: Path, output_path: Path, codec: str) -> Path:
    """Decompress an artifact file to ``output_path`` using the declared codec."""
    compressed_bytes = compressed_path.read_bytes()
    raw_bytes = decompress_bytes(compressed_bytes, codec)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(raw_bytes)
    return output_path


def get_artifact_metadata(commit_data: dict[str, Any]) -> dict[str, Any]:
    """Extract ADR 0011 artifact metadata for a commit (prefers deltaParams for DELTA commits)."""
    commit_type = commit_data.get("commitType")
    if commit_type == "DELTA" and isinstance(commit_data.get("deltaParams"), dict):
        src = commit_data["deltaParams"]
        encoding = commit_data.get("artifactEncoding") or src.get("artifactEncoding") or ARTIFACT_ENCODING_DELTA
    else:
        params_info = commit_data.get("params") or {}
        compressed = params_info.get("compressed") if isinstance(params_info, dict) else None
        src = compressed if isinstance(compressed, dict) else commit_data
        encoding = (
            commit_data.get("artifactEncoding")
            or src.get("artifactEncoding")
            or (ARTIFACT_ENCODING_DELTA if commit_type == "DELTA" else ARTIFACT_ENCODING_FULL)
        )

    return {
        "artifactEncoding": encoding,
        "codec": commit_data.get("codec") or src.get("codec"),
        "compressionMode": commit_data.get("compressionMode") or src.get("compressionMode"),
        "deltaEncoding": commit_data.get("deltaEncoding") or src.get("deltaEncoding"),
        "artifactFormatVersion": commit_data.get("artifactFormatVersion") or src.get("artifactFormatVersion"),
        "parameterDtype": commit_data.get("parameterDtype") or src.get("parameterDtype"),
        "reconstructedParamHash": commit_data.get("reconstructedParamHash"),
    }


def select_upload_artifact(commit_data: dict[str, Any], commit_dir: Path) -> tuple[Path, dict[str, Any]] | None:
    """Resolve the exact wire artifact path and metadata to upload for a commit.

    - For ``DELTA`` commits: selects ``.delta_params/<deltaParams.file>`` (never full ``params.pt``).
    - For ``CHECKPOINT`` / ``MERGE`` commits: selects compressed full artifact if recorded,
      otherwise falls back to ``commit_dir / params.file``.
    """
    commit_type = commit_data.get("commitType")
    artifact_encoding = commit_data.get("artifactEncoding")

    if commit_type == "DELTA" or artifact_encoding == ARTIFACT_ENCODING_DELTA:
        delta_info = commit_data.get("deltaParams")
        if not isinstance(delta_info, dict) or not delta_info.get("file"):
            return None
        delta_path = commit_dir / ".delta_params" / delta_info["file"]
        if not delta_path.exists():
            return None
        return delta_path, {
            **get_artifact_metadata(commit_data),
            "file": delta_info["file"],
            "hash": delta_info.get("hash") or compute_file_sha256(delta_path),
            "artifactEncoding": ARTIFACT_ENCODING_DELTA,
        }

    params_info = commit_data.get("params")
    if not isinstance(params_info, dict):
        return None

    compressed = params_info.get("compressed")
    if isinstance(compressed, dict) and compressed.get("file"):
        comp_path = commit_dir / compressed["file"]
        if comp_path.exists():
            return comp_path, {
                **get_artifact_metadata(commit_data),
                "file": compressed["file"],
                "hash": compressed.get("hash") or compute_file_sha256(comp_path),
                "artifactEncoding": ARTIFACT_ENCODING_FULL,
            }

    if params_info.get("file"):
        raw_path = commit_dir / params_info["file"]
        if raw_path.exists():
            return raw_path, {
                **get_artifact_metadata(commit_data),
                "file": params_info["file"],
                "hash": params_info.get("hash") or compute_file_sha256(raw_path),
                "artifactEncoding": ARTIFACT_ENCODING_FULL,
            }

    return None


def validate_artifact_encoding(commit_data: dict[str, Any]) -> str:
    """Strictly validate that a commit declares a supported ADR 0011 ``artifactEncoding``."""
    encoding = commit_data.get("artifactEncoding")
    if encoding not in VALID_ARTIFACT_ENCODINGS:
        commit_hash = str(commit_data.get("commitHash") or "unknown")[:16]
        raise ValueError(
            f"Commit {commit_hash} has missing or unsupported artifactEncoding: {encoding!r}. "
            f"Expected one of {', '.join(VALID_ARTIFACT_ENCODINGS)}."
        )
    return encoding
