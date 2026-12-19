"""Direct-to-storage presigned upload client for AWS S3 and Cloudflare R2 (ADR 0009).

Streams artifact bytes directly from disk to presigned S3/R2 URLs using bounded memory:
- Single presigned PUT for artifacts <= multipartThresholdBytes (default 100 MiB).
- S3 Multipart Upload with deterministic 16 MiB parts and per-part + composite SHA-256
  above multipartThresholdBytes (up to 5 GB niche-model cap).
- Never forwards FlairHub Authorization Bearer headers to object storage URLs.
"""
from __future__ import annotations

import hashlib
import math
import os
import time
from pathlib import Path
from typing import Any, Callable, Iterator

import httpx

DEFAULT_MULTIPART_THRESHOLD_BYTES = 100 * 1024 * 1024  # 100 MiB
DEFAULT_MULTIPART_PART_SIZE_BYTES = 16 * 1024 * 1024   # 16 MiB
DEFAULT_STREAM_CHUNK_BYTES = 1024 * 1024               # 1 MiB
DEFAULT_PARTS_BATCH_SIZE = 50
DEFAULT_MAX_RETRIES = 3


def _upload_timeout() -> float:
    raw = os.environ.get("FLAIR_UPLOAD_TIMEOUT")
    if raw:
        try:
            return float(raw)
        except ValueError:
            pass
    return 300.0


def compute_composite_sha256_hex(part_sha256_hex_list: list[str]) -> str:
    """Compute AWS S3 / Cloudflare R2 multipart composite SHA-256 hex digest.

    Matches backend `computeCompositeSha256Hex`:
        SHA256(raw_bytes(part_1_sha256) || raw_bytes(part_2_sha256) || ... || raw_bytes(part_N_sha256))
    """
    if not part_sha256_hex_list:
        raise ValueError("At least one part SHA-256 digest is required.")
    h = hashlib.sha256()
    for part_hex in part_sha256_hex_list:
        normalized = part_hex.strip().lower()
        h.update(bytes.fromhex(normalized))
    return h.hexdigest()


def compute_file_hashes(
    file_path: Path,
    part_size_bytes: int = DEFAULT_MULTIPART_PART_SIZE_BYTES,
    chunk_size_bytes: int = DEFAULT_STREAM_CHUNK_BYTES,
) -> tuple[int, str, list[str], str | None]:
    """Stream a file once from disk to compute size, flat SHA-256, and per-part SHA-256s.

    Returns:
        (total_size_bytes, flat_sha256_hex, part_sha256_hex_list, composite_sha256_hex_or_none)
    """
    if part_size_bytes <= 0:
        raise ValueError("part_size_bytes must be positive.")

    total_size = 0
    full_hash = hashlib.sha256()
    part_hashes: list[str] = []
    part_hash = hashlib.sha256()
    bytes_in_part = 0

    with open(file_path, "rb") as f:
        while True:
            remaining_in_part = part_size_bytes - bytes_in_part
            to_read = min(chunk_size_bytes, remaining_in_part)
            chunk = f.read(to_read)
            if not chunk:
                break
            total_size += len(chunk)
            full_hash.update(chunk)
            part_hash.update(chunk)
            bytes_in_part += len(chunk)
            if bytes_in_part == part_size_bytes:
                part_hashes.append(part_hash.hexdigest())
                part_hash = hashlib.sha256()
                bytes_in_part = 0

    if bytes_in_part > 0:
        part_hashes.append(part_hash.hexdigest())

    composite = compute_composite_sha256_hex(part_hashes) if part_hashes else None
    return total_size, full_hash.hexdigest(), part_hashes, composite


def _iter_file_range(
    file_path: Path,
    offset: int,
    length: int,
    chunk_size: int = DEFAULT_STREAM_CHUNK_BYTES,
) -> Iterator[bytes]:
    """Yield bounded byte chunks for `[offset, offset + length)` without buffering full file."""
    remaining = length
    with open(file_path, "rb") as f:
        f.seek(offset)
        while remaining > 0:
            chunk = f.read(min(chunk_size, remaining))
            if not chunk:
                break
            remaining -= len(chunk)
            yield chunk


def _put_with_retries(
    storage_client: httpx.Client,
    url: str,
    headers: dict[str, str],
    content_factory: Callable[[], Iterator[bytes]],
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> httpx.Response:
    """PUT a streamed payload directly to a presigned S3/R2 URL with bounded transient retries."""
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            response = storage_client.put(url, headers=headers, content=content_factory())
            if response.status_code in (429, 500, 502, 503, 504) and attempt < max_retries - 1:
                time.sleep(0.5 * (2 ** attempt))
                continue
            response.raise_for_status()
            return response
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            last_exc = exc
            if attempt < max_retries - 1:
                time.sleep(0.5 * (2 ** attempt))
                continue
            raise
    if last_exc is not None:
        raise last_exc
    raise RuntimeError("Direct upload failed without response.")


def upload_artifact_direct(
    *,
    repo_hash: str,
    file_path: Path,
    artifact_type: str,
    push_session_id: str,
    direct_config: dict[str, Any] | None = None,
    presign_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    parts_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    complete_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    file_extension: str | None = None,
    content_type: str = "application/octet-stream",
    base_model_upload_token: str | None = None,
    commit_session_id: str | None = None,
    initiate_token: str | None = None,
    zkml_token: str | None = None,
    zkml_receipt_token: str | None = None,
    expected_sha256: str | None = None,
    storage_client_factory: Callable[[], httpx.Client] | None = None,
    on_progress: Callable[[int, int], None] | None = None,
) -> dict[str, Any]:
    """Upload one artifact directly to S3/R2 via the FlairHub Push Manifest Upload endpoints.

    Handles single-PUT, multipart chunked upload with ETag/SHA-256 verification,
    part URL refresh on expiry, and zero-transfer cross-repo deduplication hits.
    """
    cfg = direct_config or {}
    multipart_threshold = int(cfg.get("multipartThresholdBytes") or DEFAULT_MULTIPART_THRESHOLD_BYTES)
    part_size = int(cfg.get("multipartPartSizeBytes") or DEFAULT_MULTIPART_PART_SIZE_BYTES)
    max_retries = DEFAULT_MAX_RETRIES

    size, flat_sha256, part_sha256s, composite_sha256 = compute_file_hashes(
        file_path,
        part_size_bytes=part_size,
    )
    if expected_sha256 and expected_sha256.strip().lower() != flat_sha256:
        raise ValueError(
            f"Local artifact SHA-256 mismatch for {file_path.name}: "
            f"expected {expected_sha256}, got {flat_sha256}."
        )

    ext = file_extension or file_path.suffix.lower() or ".bin"
    if not ext.startswith("."):
        ext = f".{ext}"

    is_multipart = size > multipart_threshold

    presign_payload: dict[str, Any] = {
        "pushSessionId": push_session_id,
        "artifactType": artifact_type,
        "size": size,
        "sha256": flat_sha256,
        "fileExtension": ext,
        "contentType": content_type,
    }
    if is_multipart:
        presign_payload["compositeSha256"] = composite_sha256
    if base_model_upload_token:
        presign_payload["baseModelUploadToken"] = base_model_upload_token
    if commit_session_id:
        presign_payload["commitSessionId"] = commit_session_id
    if initiate_token:
        presign_payload["initiateToken"] = initiate_token
    if zkml_token:
        presign_payload["zkmlToken"] = zkml_token
    if zkml_receipt_token:
        presign_payload["zkmlReceiptToken"] = zkml_receipt_token

    grant = presign_fn(repo_hash, presign_payload)

    # Deduplication hit — server already holds a verified canonical StorageObject and issued receipt
    if grant.get("alreadyExists") or grant.get("deduplicated"):
        return grant

    upload_id = grant["uploadId"]
    strategy = grant.get("strategy", "single_put")
    make_storage_client = storage_client_factory or (lambda: httpx.Client(timeout=_upload_timeout()))

    if strategy == "single_put":
        upload_spec = grant["upload"]
        headers = dict(upload_spec.get("headers") or {})
        # Defense-in-depth: never leak FlairHub auth headers to S3/R2
        headers.pop("Authorization", None)
        headers.pop("authorization", None)

        with make_storage_client() as storage_client:
            _put_with_retries(
                storage_client,
                upload_spec["url"],
                headers,
                lambda: _iter_file_range(file_path, 0, size),
                max_retries=max_retries,
            )
        if on_progress:
            on_progress(size, size)

        complete_payload: dict[str, Any] = {
            "pushSessionId": push_session_id,
            "uploadId": upload_id,
        }
        if base_model_upload_token:
            complete_payload["baseModelUploadToken"] = base_model_upload_token
        if commit_session_id:
            complete_payload["commitSessionId"] = commit_session_id
        if initiate_token:
            complete_payload["initiateToken"] = initiate_token
        if zkml_token:
            complete_payload["zkmlToken"] = zkml_token
        if zkml_receipt_token:
            complete_payload["zkmlReceiptToken"] = zkml_receipt_token

        return complete_fn(repo_hash, complete_payload)

    # Multipart upload (> multipartThresholdBytes)
    server_part_size = int(grant.get("partSize") or part_size)
    part_count = int(grant.get("partCount") or math.ceil(size / server_part_size))
    if server_part_size != part_size or part_count != len(part_sha256s):
        # Re-hash if backend negotiated a different part size
        size, flat_sha256, part_sha256s, composite_sha256 = compute_file_hashes(
            file_path,
            part_size_bytes=server_part_size,
        )
        part_count = len(part_sha256s)

    completed_parts: list[dict[str, Any]] = []
    bytes_uploaded = 0

    with make_storage_client() as storage_client:
        for batch_start in range(1, part_count + 1, DEFAULT_PARTS_BATCH_SIZE):
            batch_end = min(part_count, batch_start + DEFAULT_PARTS_BATCH_SIZE - 1)
            batch_request = [
                {"partNumber": part_num, "sha256": part_sha256s[part_num - 1]}
                for part_num in range(batch_start, batch_end + 1)
            ]
            parts_resp = parts_fn(
                repo_hash,
                {
                    "pushSessionId": push_session_id,
                    "uploadId": upload_id,
                    "parts": batch_request,
                },
            )
            signed_parts = parts_resp.get("parts") or []
            signed_by_num = {int(p["partNumber"]): p for p in signed_parts}

            for part_num in range(batch_start, batch_end + 1):
                part_spec = signed_by_num[part_num]
                part_offset = (part_num - 1) * server_part_size
                part_len = int(part_spec.get("size") or min(server_part_size, size - part_offset))
                headers = dict(part_spec.get("headers") or {})
                headers.pop("Authorization", None)
                headers.pop("authorization", None)

                try:
                    resp = _put_with_retries(
                        storage_client,
                        part_spec["url"],
                        headers,
                        lambda o=part_offset, l=part_len: _iter_file_range(file_path, o, l),
                        max_retries=max_retries,
                    )
                except httpx.HTTPStatusError as exc:
                    # Refresh single presigned part URL once if it expired mid-push (HTTP 403)
                    if exc.response is None or exc.response.status_code != 403:
                        raise
                    refreshed = parts_fn(
                        repo_hash,
                        {
                            "pushSessionId": push_session_id,
                            "uploadId": upload_id,
                            "parts": [{"partNumber": part_num, "sha256": part_sha256s[part_num - 1]}],
                        },
                    )
                    refreshed_spec = (refreshed.get("parts") or [])[0]
                    refreshed_headers = dict(refreshed_spec.get("headers") or {})
                    refreshed_headers.pop("Authorization", None)
                    refreshed_headers.pop("authorization", None)
                    resp = _put_with_retries(
                        storage_client,
                        refreshed_spec["url"],
                        refreshed_headers,
                        lambda o=part_offset, l=part_len: _iter_file_range(file_path, o, l),
                        max_retries=max_retries,
                    )

                etag = (resp.headers.get("ETag") or resp.headers.get("etag") or "").strip()
                if not etag:
                    raise RuntimeError(f"Object storage response for part {part_num} did not include an ETag header.")

                completed_parts.append(
                    {
                        "partNumber": part_num,
                        "etag": etag,
                        "sha256": part_sha256s[part_num - 1],
                    }
                )
                bytes_uploaded += part_len
                if on_progress:
                    on_progress(bytes_uploaded, size)

    completed_parts.sort(key=lambda p: p["partNumber"])
    complete_payload = {
        "pushSessionId": push_session_id,
        "uploadId": upload_id,
        "parts": completed_parts,
    }
    if base_model_upload_token:
        complete_payload["baseModelUploadToken"] = base_model_upload_token
    if commit_session_id:
        complete_payload["commitSessionId"] = commit_session_id
    if initiate_token:
        complete_payload["initiateToken"] = initiate_token
    if zkml_token:
        complete_payload["zkmlToken"] = zkml_token
    if zkml_receipt_token:
        complete_payload["zkmlReceiptToken"] = zkml_receipt_token

    return complete_fn(repo_hash, complete_payload)
