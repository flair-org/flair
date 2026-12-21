"""Tests for CanonicalTensorStreamV1 (ADR 0011)."""
from __future__ import annotations

import struct

import numpy as np
import pytest

from flair_cli.cli.utils.canonical_tensor_hash import (
    DTYPE_TAGS,
    FORMAT_VERSION,
    MAGIC,
    compute_reconstructed_param_hash,
    infer_parameter_dtype,
    serialize_canonical_tensor_stream_v1,
)


def test_stream_header_and_bytewise_utf8_ordering():
    params = {
        "z": np.array([1.0], dtype=np.float32),
        "a": np.array([2.0], dtype=np.float32),
        "B": np.array([3.0], dtype=np.float32),  # ASCII 66 < 'a' (97)
    }
    raw = serialize_canonical_tensor_stream_v1(params)
    assert raw.startswith(MAGIC)
    version, count = struct.unpack_from("<II", raw, len(MAGIC))
    assert version == FORMAT_VERSION
    assert count == 3

    # Verify insertion order invariance.
    reordered = {"a": params["a"], "z": params["z"], "B": params["B"]}
    assert serialize_canonical_tensor_stream_v1(reordered) == raw
    assert compute_reconstructed_param_hash(reordered) == compute_reconstructed_param_hash(params)


def test_non_contiguous_and_transposed_views_match():
    base = np.arange(12, dtype=np.float32).reshape(3, 4)
    transposed = base.T  # non-contiguous Fortran-like view
    contiguous_copy = np.ascontiguousarray(transposed)
    assert not transposed.flags["C_CONTIGUOUS"]
    assert compute_reconstructed_param_hash({"w": transposed}) == compute_reconstructed_param_hash(
        {"w": contiguous_copy}
    )


def test_negative_zero_normalized_across_float_dtypes():
    for dtype in (np.float16, np.float32, np.float64):
        pos = {"w": np.array([0.0, 1.5], dtype=dtype)}
        neg = {"w": np.array([-0.0, 1.5], dtype=dtype)}
        assert compute_reconstructed_param_hash(pos) == compute_reconstructed_param_hash(neg)


def test_multiple_nan_bit_patterns_canonicalized_and_infinities_preserved():
    nan_specs = [
        (np.float16, np.uint16, 0x7E01, 0xFE55),
        (np.float32, np.uint32, 0x7FC00001, 0xFFC01234),
        (np.float64, np.uint64, 0x7FF8000000000001, 0xFFF800000000ABCD),
    ]
    for f_dtype, u_dtype, pat_a, pat_b in nan_specs:
        a = np.array([pat_a], dtype=u_dtype).view(f_dtype)
        b = np.array([pat_b], dtype=u_dtype).view(f_dtype)
        assert compute_reconstructed_param_hash({"n": a}) == compute_reconstructed_param_hash({"n": b})

        pos_inf = np.array([np.inf], dtype=f_dtype)
        neg_inf = np.array([-np.inf], dtype=f_dtype)
        assert compute_reconstructed_param_hash({"x": pos_inf}) != compute_reconstructed_param_hash(
            {"x": neg_inf}
        )


def test_empty_and_scalar_tensors():
    params = {
        "empty": np.empty((0, 4), dtype=np.float32),
        "scalar": np.array(3.25, dtype=np.float64),
        "flag": np.array(True, dtype=np.bool_),
    }
    raw = serialize_canonical_tensor_stream_v1(params)
    assert len(raw) > len(MAGIC) + 8
    assert infer_parameter_dtype(params) == "mixed"


def test_endianness_invariance():
    be = np.array([1.0, 2.5, -3.75], dtype=">f4")
    le = np.array([1.0, 2.5, -3.75], dtype="<f4")
    assert serialize_canonical_tensor_stream_v1({"w": be}) == serialize_canonical_tensor_stream_v1({"w": le})


def test_all_supported_dtypes_accepted_and_unsupported_rejected():
    for dtype_name in DTYPE_TAGS:
        arr = np.zeros((2,), dtype=np.dtype(dtype_name))
        assert len(compute_reconstructed_param_hash({"t": arr})) == 64

    with pytest.raises(ValueError, match="Unsupported tensor dtype"):
        compute_reconstructed_param_hash({"c": np.array([1 + 2j], dtype=np.complex64)})

    with pytest.raises(ValueError, match="Unsupported tensor dtype"):
        compute_reconstructed_param_hash({"s": np.array(["hello"])})


def test_cross_framework_pytorch_parity():
    torch = pytest.importorskip("torch")
    np_params = {
        "layer.weight": np.arange(6, dtype=np.float32).reshape(2, 3),
        "layer.bias": np.array([0.0, -0.0], dtype=np.float32),
        "flag": np.array([True, False], dtype=np.bool_),
    }
    torch_params = {k: torch.from_numpy(v.copy()) for k, v in np_params.items()}
    assert serialize_canonical_tensor_stream_v1(np_params) == serialize_canonical_tensor_stream_v1(
        torch_params
    )
    assert compute_reconstructed_param_hash(np_params) == compute_reconstructed_param_hash(torch_params)


def test_cross_framework_tensorflow_parity(tmp_path, monkeypatch):
    monkeypatch.setenv("KERAS_HOME", str(tmp_path))
    try:
        import tensorflow as tf
    except (ImportError, OSError) as exc:
        pytest.skip(f"TensorFlow unavailable in this environment: {exc}")
    np_params = {
        "dense.kernel": np.arange(6, dtype=np.float32).reshape(2, 3),
        "dense.bias": np.array([-0.0, 1.0], dtype=np.float32),
    }
    tf_params = {k: tf.constant(v) for k, v in np_params.items()}
    assert serialize_canonical_tensor_stream_v1(np_params) == serialize_canonical_tensor_stream_v1(
        tf_params
    )
