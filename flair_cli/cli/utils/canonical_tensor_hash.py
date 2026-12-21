"""Canonical Tensor Serialization & Parameter-State Hashing (v1).

Implements the frozen ``CanonicalTensorStreamV1`` specification from ADR 0011:
- Header: magic ``FLAIR-TENSOR-HASH`` + ``formatVersion`` (uint32 LE, 1) + ``tensorCount`` (uint32 LE)
- Ordering: valid UTF-8 byte-wise unsigned lexicographical sort; rejects duplicates; no Unicode normalization
- Per-tensor fields:
    name_len (uint32 LE) | name (UTF-8) | dtype_tag (uint32 LE) |
    rank (uint32 LE) | shape (uint64[] LE) | data_len (uint64 LE) | data (C-contiguous LE bytes)
- Supported dtypes: float16, float32, float64, int8, int16, int32, int64,
                    uint8, uint16, uint32, uint64, bool
- Float normalization: -0.0 -> +0.0, all NaN bit patterns -> canonical quiet NaN per dtype,
                       preserve +/-Inf and all finite values exactly.
"""
from __future__ import annotations

import hashlib
import struct
from collections.abc import Mapping
from typing import Any

import numpy as np

MAGIC = b"FLAIR-TENSOR-HASH"
FORMAT_VERSION = 1

# Fixed, versioned numeric enum for CanonicalTensorStreamV1 dtypes.
DTYPE_TAGS: dict[str, int] = {
    "float16": 1,
    "float32": 2,
    "float64": 3,
    "int8": 10,
    "int16": 11,
    "int32": 12,
    "int64": 13,
    "uint8": 20,
    "uint16": 21,
    "uint32": 22,
    "uint64": 23,
    "bool": 30,
}

# Canonical quiet NaN bit patterns (little-endian integer bit view) per IEEE-754 float dtype.
_FLOAT_SPECS: dict[str, tuple[Any, int, int, int, int]] = {
    # name: (uint_dtype, neg_zero_bits, exp_mask, frac_mask, canonical_qnan_bits)
    "float16": (np.uint16, 0x8000, 0x7C00, 0x03FF, 0x7E00),
    "float32": (np.uint32, 0x80000000, 0x7F800000, 0x007FFFFF, 0x7FC00000),
    "float64": (
        np.uint64,
        0x8000000000000000,
        0x7FF0000000000000,
        0x000FFFFFFFFFFFFF,
        0x7FF8000000000000,
    ),
}

_NUMPY_DTYPE_TO_NAME: dict[str, str] = {
    np.dtype("float16").name: "float16",
    np.dtype("float32").name: "float32",
    np.dtype("float64").name: "float64",
    np.dtype("int8").name: "int8",
    np.dtype("int16").name: "int16",
    np.dtype("int32").name: "int32",
    np.dtype("int64").name: "int64",
    np.dtype("uint8").name: "uint8",
    np.dtype("uint16").name: "uint16",
    np.dtype("uint32").name: "uint32",
    np.dtype("uint64").name: "uint64",
    np.dtype("bool").name: "bool",
}


def _to_numpy_array(value: Any) -> np.ndarray:
    """Convert a PyTorch, TensorFlow, or NumPy tensor-like object to a NumPy array without casting."""
    if isinstance(value, np.ndarray):
        return value

    # PyTorch tensors
    if hasattr(value, "detach") and callable(value.detach):
        tensor = value.detach()
        if hasattr(tensor, "cpu") and callable(tensor.cpu):
            tensor = tensor.cpu()
        if hasattr(tensor, "numpy") and callable(tensor.numpy):
            return tensor.numpy()

    # TensorFlow tensors / EagerTensors
    if hasattr(value, "numpy") and callable(value.numpy):
        arr = value.numpy()
        if isinstance(arr, np.ndarray):
            return arr
        return np.asarray(arr)

    return np.asarray(value)


def _normalize_dtype_name(arr: np.ndarray) -> str:
    """Return the canonical dtype name or raise ValueError for unsupported dtypes."""
    base_name = np.dtype(arr.dtype.str.lstrip("<>=")).name
    canonical = _NUMPY_DTYPE_TO_NAME.get(base_name)
    if canonical is None:
        raise ValueError(
            f"Unsupported tensor dtype '{arr.dtype}' for CanonicalTensorStreamV1. "
            f"Supported dtypes: {', '.join(sorted(DTYPE_TAGS.keys()))}"
        )
    return canonical


def _canonical_tensor_bytes(arr: np.ndarray, dtype_name: str) -> bytes:
    """Return row-major (C-contiguous), little-endian, value-normalized raw bytes."""
    le_dtype = np.dtype(dtype_name).newbyteorder("<")
    contiguous = np.ascontiguousarray(arr.astype(le_dtype, copy=False))

    spec = _FLOAT_SPECS.get(dtype_name)
    if spec is not None and contiguous.size > 0:
        uint_dtype, neg_zero_bits, exp_mask, frac_mask, qnan_bits = spec
        # Work on a copy so we never mutate the caller's array in place.
        bits = np.ascontiguousarray(contiguous).view(np.dtype(uint_dtype).newbyteorder("<")).copy()
        neg_zero_mask = bits == neg_zero_bits
        if np.any(neg_zero_mask):
            bits[neg_zero_mask] = 0
        nan_mask = ((bits & exp_mask) == exp_mask) & ((bits & frac_mask) != 0)
        if np.any(nan_mask):
            bits[nan_mask] = qnan_bits
        return bits.tobytes(order="C")

    return contiguous.tobytes(order="C")


def _iter_canonical_chunks(params: Mapping[str, Any]):
    """Yield canonical byte chunks matching CanonicalTensorStreamV1."""
    if not isinstance(params, Mapping):
        raise ValueError("Parameters must be a mapping from tensor name to tensor value.")

    entries: list[tuple[bytes, str, Any]] = []
    seen_names: set[bytes] = set()

    for raw_name, value in params.items():
        if not isinstance(raw_name, str):
            raise ValueError(f"Tensor name must be a valid UTF-8 string, got {type(raw_name).__name__}.")
        try:
            name_bytes = raw_name.encode("utf-8", errors="strict")
        except UnicodeEncodeError as exc:
            raise ValueError(f"Tensor name is not valid UTF-8: {raw_name!r}") from exc
        if name_bytes in seen_names:
            raise ValueError(f"Duplicate tensor name in parameter state: {raw_name!r}")
        seen_names.add(name_bytes)
        entries.append((name_bytes, raw_name, value))

    # Unsigned byte-wise lexicographical ordering over raw UTF-8 bytes.
    entries.sort(key=lambda item: item[0])

    # Stream header: Magic + formatVersion (uint32 LE) + tensorCount (uint32 LE)
    yield MAGIC
    yield struct.pack("<II", FORMAT_VERSION, len(entries))

    for name_bytes, raw_name, value in entries:
        arr = _to_numpy_array(value)
        try:
            dtype_name = _normalize_dtype_name(arr)
        except ValueError as exc:
            raise ValueError(f"Tensor '{raw_name}': {exc}") from exc

        dtype_tag = DTYPE_TAGS[dtype_name]
        shape = tuple(int(dim) for dim in arr.shape)
        data_bytes = _canonical_tensor_bytes(arr, dtype_name)

        yield struct.pack("<I", len(name_bytes))
        yield name_bytes
        yield struct.pack("<II", dtype_tag, len(shape))
        if shape:
            yield struct.pack(f"<{len(shape)}Q", *shape)
        yield struct.pack("<Q", len(data_bytes))
        yield data_bytes


def serialize_canonical_tensor_stream_v1(params: Mapping[str, Any]) -> bytes:
    """Serialize a model parameter mapping into the full CanonicalTensorStreamV1 byte stream."""
    return b"".join(_iter_canonical_chunks(params))


def compute_reconstructed_param_hash(params: Mapping[str, Any]) -> str:
    """Compute SHA-256 hex digest of CanonicalTensorStreamV1 for the given parameter mapping."""
    digest = hashlib.sha256()
    for chunk in _iter_canonical_chunks(params):
        digest.update(chunk)
    return digest.hexdigest()


def infer_parameter_dtype(params: Mapping[str, Any]) -> str:
    """Infer the primary canonical parameter dtype ('float32', etc., or 'mixed')."""
    dtypes: set[str] = set()
    for value in params.values():
        arr = _to_numpy_array(value)
        dtypes.add(_normalize_dtype_name(arr))
    if not dtypes:
        return "unknown"
    if len(dtypes) == 1:
        return next(iter(dtypes))
    return "mixed"
