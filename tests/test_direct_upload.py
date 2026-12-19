"""Offline unit and integration tests for S3/R2 direct-to-storage presigned uploads (ADR 0009)."""
from __future__ import annotations

import base64
import hashlib
import json
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from flair_cli.api.direct_upload import (
    compute_composite_sha256_hex,
    compute_file_hashes,
    upload_artifact_direct,
)
from flair_cli.main import app


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class _FakeStorageClient:
    """Minimal httpx.Client stand-in capturing PUT payloads and verifying no auth header leak."""

    def __init__(self, *, expire_once_on_part: int | None = None):
        self.calls: list[dict] = []
        self._expire_once_on_part = expire_once_on_part
        self._expired_triggered = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def put(self, url: str, headers: dict, content):
        body = b"".join(content) if not isinstance(content, (bytes, bytearray)) else bytes(content)
        self.calls.append({"url": url, "headers": dict(headers), "body": body})

        assert "Authorization" not in headers
        assert "authorization" not in headers

        req = httpx.Request("PUT", url, headers=headers)
        if self._expire_once_on_part and f"partNumber={self._expire_once_on_part}" in url and not self._expired_triggered:
            self._expired_triggered = True
            return httpx.Response(403, text="ExpiredRequest", request=req)

        # Validate ChecksumSHA256 just like AWS S3 / Cloudflare R2
        expected_b64 = headers.get("x-amz-checksum-sha256")
        if expected_b64:
            actual_b64 = base64.b64encode(hashlib.sha256(body).digest()).decode("ascii")
            assert actual_b64 == expected_b64, "S3/R2 BadDigest: checksum mismatch"

        etag = f'"{hashlib.md5(body).hexdigest()}"'
        return httpx.Response(200, headers={"ETag": etag}, request=req)


def test_compute_file_hashes_matches_composite_sha256(tmp_path: Path):
    part1 = b"A" * 16
    part2 = b"B" * 10
    full = part1 + part2
    f = tmp_path / "weights.bin"
    f.write_bytes(full)

    size, flat, parts, composite = compute_file_hashes(f, part_size_bytes=16, chunk_size_bytes=7)
    assert size == 26
    assert flat == _sha256_hex(full)
    assert parts == [_sha256_hex(part1), _sha256_hex(part2)]
    assert composite == compute_composite_sha256_hex(parts)


def test_upload_artifact_direct_single_put_and_no_auth_leak(tmp_path: Path):
    payload = b"single-put-model-weights-v1"
    f = tmp_path / "base.pt"
    f.write_bytes(payload)
    sha = _sha256_hex(payload)
    checksum_b64 = base64.b64encode(bytes.fromhex(sha)).decode("ascii")

    fake_s3 = _FakeStorageClient()
    presign_calls = []
    complete_calls = []

    def presign_fn(repo_hash, body):
        presign_calls.append((repo_hash, body))
        return {
            "alreadyExists": False,
            "uploadId": "up-1",
            "strategy": "single_put",
            "upload": {
                "url": "https://s3.flair.test/staging/sess/up-1",
                "method": "PUT",
                "headers": {
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(len(payload)),
                    "x-amz-checksum-sha256": checksum_b64,
                    # Ensure accidental Authorization header from server spec is stripped
                    "Authorization": "Bearer should-never-leak",
                },
            },
        }

    def complete_fn(repo_hash, body):
        complete_calls.append((repo_hash, body))
        return {"baseModelReceiptToken": "bm-receipt-jwt", "cid": f"sha256:{sha}"}

    result = upload_artifact_direct(
        repo_hash="repo-1",
        file_path=f,
        artifact_type="base_model",
        push_session_id="push-1",
        direct_config={"multipartThresholdBytes": 1024, "multipartPartSizeBytes": 512},
        presign_fn=presign_fn,
        parts_fn=lambda *_: pytest.fail("parts_fn should not be called for single_put"),
        complete_fn=complete_fn,
        base_model_upload_token="bm-up-jwt",
        storage_client_factory=lambda: fake_s3,
    )

    assert result["baseModelReceiptToken"] == "bm-receipt-jwt"
    assert len(presign_calls) == 1
    assert "compositeSha256" not in presign_calls[0][1]
    assert len(fake_s3.calls) == 1
    assert fake_s3.calls[0]["body"] == payload
    assert len(complete_calls) == 1
    assert complete_calls[0][1]["uploadId"] == "up-1"


def test_upload_artifact_direct_dedup_hit_skips_storage_transfer(tmp_path: Path):
    f = tmp_path / "model.safetensors"
    f.write_bytes(b"already-stored-weights")

    result = upload_artifact_direct(
        repo_hash="repo-1",
        file_path=f,
        artifact_type="params",
        push_session_id="push-1",
        presign_fn=lambda *_: {
            "alreadyExists": True,
            "deduplicated": True,
            "paramsReceiptToken": "dedup-receipt",
            "paramsIpfsId": "obj-123",
        },
        parts_fn=lambda *_: pytest.fail("parts_fn must not be called on dedup hit"),
        complete_fn=lambda *_: pytest.fail("complete_fn must not be called on dedup hit"),
        storage_client_factory=lambda: pytest.fail("storage client must not be used on dedup hit"),
    )

    assert result["deduplicated"] is True
    assert result["paramsReceiptToken"] == "dedup-receipt"


def test_upload_artifact_direct_multipart_with_part_refresh(tmp_path: Path):
    part1 = b"1" * 16
    part2 = b"2" * 10
    full = part1 + part2
    f = tmp_path / "large.safetensors"
    f.write_bytes(full)

    p1_sha = _sha256_hex(part1)
    p2_sha = _sha256_hex(part2)
    expected_comp = compute_composite_sha256_hex([p1_sha, p2_sha])

    fake_s3 = _FakeStorageClient(expire_once_on_part=2)
    presign_bodies = []
    parts_requests = []
    complete_bodies = []

    def presign_fn(_repo_hash, body):
        presign_bodies.append(body)
        return {
            "alreadyExists": False,
            "uploadId": "up-mp-1",
            "strategy": "multipart",
            "partSize": 16,
            "partCount": 2,
        }

    def parts_fn(_repo_hash, body):
        parts_requests.append(body)
        signed = []
        for req_p in body["parts"]:
            num = req_p["partNumber"]
            raw = part1 if num == 1 else part2
            b64 = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
            signed.append(
                {
                    "partNumber": num,
                    "size": len(raw),
                    "url": f"https://s3.flair.test/staging/sess/up-mp-1?partNumber={num}",
                    "headers": {
                        "Content-Length": str(len(raw)),
                        "x-amz-checksum-sha256": b64,
                    },
                }
            )
        return {"parts": signed}

    def complete_fn(_repo_hash, body):
        complete_bodies.append(body)
        return {"paramsReceiptToken": "mp-receipt", "paramsIpfsId": "obj-mp-1"}

    res = upload_artifact_direct(
        repo_hash="repo-1",
        file_path=f,
        artifact_type="params",
        push_session_id="push-1",
        direct_config={"multipartThresholdBytes": 20, "multipartPartSizeBytes": 16},
        presign_fn=presign_fn,
        parts_fn=parts_fn,
        complete_fn=complete_fn,
        commit_session_id="cs-1",
        initiate_token="init-jwt",
        zkml_token="ckpt-zkml-jwt",
        storage_client_factory=lambda: fake_s3,
    )

    assert res["paramsReceiptToken"] == "mp-receipt"
    assert presign_bodies[0]["compositeSha256"] == expected_comp
    # Initial batch of 2 + 1 refresh request for expired part 2
    assert len(parts_requests) == 2
    assert len(complete_bodies) == 1
    assert [p["partNumber"] for p in complete_bodies[0]["parts"]] == [1, 2]
    assert all(p["etag"].startswith('"') for p in complete_bodies[0]["parts"])


def test_push_command_uses_direct_s3_for_basemodel_checkpoint_and_skips_proxy(
    tmp_path: Path,
    cli_runner,
    multi_actor_env,
):
    actor = multi_actor_env["actor_a"]
    import os

    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])

    flair_dir = actor["cwd"] / ".flair"
    flair_dir.mkdir(parents=True, exist_ok=True)
    (flair_dir / "repo.json").write_text(
        json.dumps({"hash": "repo-direct-1", "repoHash": "repo-direct-1", "ownerAddress": actor["wallet"], "metadata": {"framework": "PyTorch"}}),
        encoding="utf-8",
    )
    (flair_dir / "branches.json").write_text(
        json.dumps([{"name": "main", "branchHash": "branch-main-1"}]),
        encoding="utf-8",
    )
    (flair_dir / "HEAD").write_text(
        json.dumps({"currentBranch": "main", "branchHash": "branch-main-1", "latestCommitHash": "local-c1"}),
        encoding="utf-8",
    )

    bm_dir = flair_dir / ".basemodel"
    bm_dir.mkdir(parents=True, exist_ok=True)
    bm_bytes = b"foundation-model-bytes"
    (bm_dir / "base.pt").write_bytes(bm_bytes)
    (flair_dir / "basemodel.json").write_text(
        json.dumps(
            {
                "status": "STAGED",
                "fileName": "base.pt",
                "stagedFile": "base.pt",
                "fileExtension": ".pt",
                "size": len(bm_bytes),
                "sha256": _sha256_hex(bm_bytes),
            }
        ),
        encoding="utf-8",
    )

    c_dir = flair_dir / ".local_commits" / "local-c1"
    c_dir.mkdir(parents=True, exist_ok=True)
    params_bytes = b"checkpoint-params-bytes"
    (c_dir / "params.pt").write_bytes(params_bytes)
    (c_dir / "commit.json").write_text(
        json.dumps(
            {
                "commitHash": "local-c1",
                "previousCommitHash": "_GENESIS_COMMIT_",
                "commitType": "CHECKPOINT",
                "status": "FINALIZED",
                "message": "genesis checkpoint",
                "timestamp": "2026-12-17T00:00:00Z",
                "params": {"file": "params.pt", "size": len(params_bytes)},
                "metrics": {"accuracy": 0.9},
            }
        ),
        encoding="utf-8",
    )

    manifest_resp = {
        "pushSessionId": "push-sess-999",
        "branchHash": "branch-main-1",
        "upToDate": False,
        "uploadMode": "direct_s3",
        "directUpload": {
            "multipartThresholdBytes": 100 * 1024 * 1024,
            "multipartPartSizeBytes": 16 * 1024 * 1024,
        },
        "existingCommitHashMap": {},
        "baseModel": {
            "needsUpload": True,
            "uploadToken": "bm-upload-jwt",
            "fileExtension": ".pt",
        },
        "missingCommits": [
            {
                "localCommitHash": "local-c1",
                "sessionId": "cs-1",
                "initiateToken": "init-jwt-1",
                "zkmlToken": "zkml-ckpt-jwt-1",
                "needsZkp": False,
                "needsParams": True,
            }
        ],
    }

    direct_calls = []

    def fake_direct_upload(**kwargs):
        direct_calls.append(kwargs["artifact_type"])
        if kwargs["artifact_type"] == "base_model":
            return {
                "baseModelReceiptToken": "bm-receipt-jwt",
                "cid": "sha256:bm",
                "fileExtension": ".pt",
                "url": "https://s3.flair.test/get/bm",
            }
        return {
            "paramsReceiptToken": "params-receipt-jwt",
            "zkmlReceiptToken": "zkml-ckpt-receipt-jwt",
            "paramsIpfsId": "storage-obj-1",
        }

    with patch("flair_cli.cli.push._check_remote_repo_exists", return_value=True), \
         patch("flair_cli.cli.push._get_remote_repo_info", return_value={"baseModelHash": None, "isEmpty": True}), \
         patch("flair_cli.cli.push._get_remote_latest_commit", return_value=None), \
         patch("flair_cli.cli.push._resolve_optional_ssh_identity", return_value=None), \
         patch("flair_cli.cli.push.api_client.push_manifest", return_value=manifest_resp), \
         patch("flair_cli.cli.push.api_client.push_basemodel_upload") as mock_proxy_bm, \
         patch("flair_cli.cli.push.upload_artifact_direct", side_effect=fake_direct_upload), \
         patch("flair_cli.cli.push.api_client.push_finalize", return_value={"branchHead": "auth-sha-1", "commitHashMap": {"local-c1": "auth-sha-1"}}) as mock_finalize:
        res = cli_runner.invoke(app, ["push"])
        assert res.exit_code == 0, f"Output: {res.output}"
        assert direct_calls == ["base_model", "params"]
        mock_proxy_bm.assert_not_called()
        final_payload = mock_finalize.call_args[0][1]
        assert final_payload["baseModelReceiptToken"] == "bm-receipt-jwt"
        assert final_payload["commits"][0]["zkmlReceiptToken"] == "zkml-ckpt-receipt-jwt"
        assert final_payload["commits"][0]["paramsReceiptToken"] == "params-receipt-jwt"
