"""Push API operations: Push Manifest Handshake, Base Model Staged Upload, and Finalization."""
from pathlib import Path
from typing import Dict, Any
from .utils import _base_url, _client_with_auth


def _resolve_push_client():
    try:
        import sys
        return getattr(sys.modules.get("flair_cli.cli.push"), "_client_with_auth", _client_with_auth)
    except Exception:
        return _client_with_auth


def push_manifest(repo_hash: str, manifest: Dict[str, Any]) -> Dict[str, Any]:
    """Submit push manifest to negotiate missing commits, base model eligibility, and upload sessions."""
    _c_auth = _resolve_push_client()
    with _c_auth() as client:
        r = client.post(f"{_base_url()}/api/repo/hash/{repo_hash}/push/manifest", json=manifest)
        r.raise_for_status()
        res_data = r.json()
        return res_data.get("data", res_data)


def push_basemodel_upload(
    repo_hash: str,
    file_path: Path,
    push_session_id: str,
    upload_token: str,
    sha256: str,
) -> Dict[str, Any]:
    """Upload staged Base Model bytes to the dedicated push-scoped endpoint.

    Reads bytes into memory and closes the OS file handle prior to upload so Windows
    directory/file operations never encounter handle locks.
    """
    _c_auth = _resolve_push_client()
    with open(file_path, "rb") as f:
        payload_bytes = f.read()

    files = {"baseModel": (file_path.name, payload_bytes, "application/octet-stream")}
    data = {
        "pushSessionId": push_session_id,
        "baseModelUploadToken": upload_token,
        "sha256": sha256,
    }
    with _c_auth() as client:
        r = client.post(
            f"{_base_url()}/api/repo/hash/{repo_hash}/push/basemodel-upload",
            files=files,
            data=data,
        )
        r.raise_for_status()
        res_data = r.json()
        return res_data.get("data", res_data)


def push_finalize(repo_hash: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Finalize push session and receive authoritative commit hash reconciliation map."""
    _c_auth = _resolve_push_client()
    with _c_auth() as client:
        r = client.post(f"{_base_url()}/api/repo/hash/{repo_hash}/push/finalize", json=payload)
        r.raise_for_status()
        res_data = r.json()
        return res_data.get("data", res_data)


def push_upload_presign(repo_hash: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Request a session-scoped presigned Upload Grant (or deduplicated receipt) for direct S3/R2 upload."""
    _c_auth = _resolve_push_client()
    with _c_auth() as client:
        r = client.post(f"{_base_url()}/api/repo/hash/{repo_hash}/push/uploads/presign", json=payload)
        r.raise_for_status()
        res_data = r.json()
        return res_data.get("data", res_data)


def push_upload_parts(repo_hash: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Mint or refresh presigned UploadPart URLs for an active multipart Staged Upload."""
    _c_auth = _resolve_push_client()
    with _c_auth() as client:
        r = client.post(f"{_base_url()}/api/repo/hash/{repo_hash}/push/uploads/parts", json=payload)
        r.raise_for_status()
        res_data = r.json()
        return res_data.get("data", res_data)


def push_upload_complete(repo_hash: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Complete and verify a direct-to-storage Staged Upload and receive a signed Upload Receipt."""
    _c_auth = _resolve_push_client()
    with _c_auth() as client:
        r = client.post(f"{_base_url()}/api/repo/hash/{repo_hash}/push/uploads/complete", json=payload)
        r.raise_for_status()
        res_data = r.json()
        return res_data.get("data", res_data)
