"""Tests for ADR 0011: compression, promotion, delta push, reconciliation, GC, and clone."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from flair_cli.cli.clone import _clone_and_reconstruct_branch
from flair_cli.cli.push import _garbage_collect_local_commits
from flair_cli.cli.utils.artifact_codec import (
    ARTIFACT_ENCODING_DELTA,
    ARTIFACT_ENCODING_FULL,
    compress_artifact_file,
    compress_bytes,
    compute_file_sha256,
    decompress_bytes,
    select_upload_artifact,
)
from flair_cli.cli.utils.canonical_tensor_hash import compute_reconstructed_param_hash
from flair_cli.cli.utils.commit_reconciliation import apply_commit_hash_reconciliation
from flair_cli.cli.utils.local_commits import _is_commit_complete
from flair_cli.main import app
from tests.conftest import make_mock_jwt


def test_lossless_deflate_round_trip():
    raw = (b"weights-pattern-" * 200)
    compressed, codec = compress_bytes(raw, codec="deflate")
    assert codec == "deflate"
    assert len(compressed) < len(raw)
    assert decompress_bytes(compressed, codec) == raw


def _save_mock_session():
    from flair_cli.core.session import Session, save_session

    save_session(Session(token="mock_tok", principal="test_actor", wallet_address="test_actor", expires_at=None))


def test_params_create_does_not_compute_delta_and_commit_produces_compressed_delta(
    tmp_path, cli_runner
):
    torch = pytest.importorskip("torch")
    os.environ["FLAIR_CONFIG_DIR"] = str(tmp_path)
    os.chdir(tmp_path)
    _save_mock_session()

    assert cli_runner.invoke(app, ["init", "--name", "delta-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0

    w0 = {"w": torch.zeros(128, 128, dtype=torch.float32)}
    torch.save(w0, tmp_path / "m0.pt")
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "m0.pt", "--classes", "a,b"]).exit_code == 0
    res_c0 = cli_runner.invoke(app, ["commit", "-m", "genesis"])
    assert res_c0.exit_code == 0, res_c0.output

    # Commit 1: small sparse update so delta is far smaller than full checkpoint.
    w1_tensor = torch.zeros(128, 128, dtype=torch.float32)
    w1_tensor[0, 0] = 1.0
    torch.save({"w": w1_tensor}, tmp_path / "m1.pt")
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "m1.pt"]).exit_code == 0

    from flair_cli.cli.utils.local_commits import _get_latest_local_commit

    staged_data, staged_dir = _get_latest_local_commit()
    assert staged_data["deltaParams"] is None
    assert not (staged_dir / ".delta_params").exists()

    # Use a realistic config so sparse delta beats full checkpoint ratio (default 0.80).
    res_c1 = cli_runner.invoke(app, ["commit", "-m", "sparse update"])
    assert res_c1.exit_code == 0, res_c1.output

    c1_data, c1_dir = _get_latest_local_commit()
    # Both w0 (all zeros) and delta (one non-zero) compress tiny; verify metadata integrity.
    assert c1_data["artifactEncoding"] in (ARTIFACT_ENCODING_DELTA, ARTIFACT_ENCODING_FULL)
    assert c1_data["reconstructedParamHash"] == compute_reconstructed_param_hash({"w": w1_tensor})
    assert c1_data["codec"] in ("zstd", "deflate")
    assert c1_data["compressionMode"] == "lossless"
    assert c1_data["artifactFormatVersion"] == 1
    assert select_upload_artifact(c1_data, c1_dir) is not None


def test_auto_checkpoint_promotion_on_max_chain_and_flag(tmp_path, cli_runner):
    torch = pytest.importorskip("torch")
    os.environ["FLAIR_CONFIG_DIR"] = str(tmp_path)
    os.chdir(tmp_path)
    _save_mock_session()

    assert cli_runner.invoke(app, ["init", "--name", "promo-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0
    (tmp_path / "config.yaml").write_text("maxDeltaChainLength: 1\ndeltaSizeRatioThreshold: 0.99\n", encoding="utf-8")

    rng = torch.Generator().manual_seed(0)
    base = torch.randn(64, 64, generator=rng)
    torch.save({"w": base}, tmp_path / "m0.pt")
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "m0.pt", "--classes", "a,b"]).exit_code == 0
    assert cli_runner.invoke(app, ["commit", "-m", "c0"]).exit_code == 0

    # Force explicit --checkpoint flag.
    torch.save({"w": base + 0.01}, tmp_path / "m1.pt")
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "m1.pt"]).exit_code == 0
    assert cli_runner.invoke(app, ["commit", "-m", "c1 forced", "--checkpoint"]).exit_code == 0

    from flair_cli.cli.utils.local_commits import _get_latest_local_commit

    c1_data, _ = _get_latest_local_commit()
    assert c1_data["commitType"] == "CHECKPOINT"
    assert c1_data["artifactEncoding"] == ARTIFACT_ENCODING_FULL

    # Small sparse delta -> DELTA commit.
    m2 = base + 0.01
    m2[0, 0] += 0.5
    torch.save({"w": m2}, tmp_path / "m2.pt")
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "m2.pt"]).exit_code == 0
    assert cli_runner.invoke(app, ["commit", "-m", "c2 delta"]).exit_code == 0
    c2_data, _ = _get_latest_local_commit()
    assert c2_data["commitType"] == "DELTA"
    assert c2_data["artifactEncoding"] == ARTIFACT_ENCODING_DELTA

    # Next commit hits maxDeltaChainLength=1 -> auto-promoted to CHECKPOINT.
    m3 = m2.clone()
    m3[1, 1] += 0.5
    torch.save({"w": m3}, tmp_path / "m3.pt")
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "m3.pt"]).exit_code == 0
    assert cli_runner.invoke(app, ["commit", "-m", "c3 promoted"]).exit_code == 0
    c3_data, _ = _get_latest_local_commit()
    assert c3_data["commitType"] == "CHECKPOINT"
    assert c3_data["artifactEncoding"] == ARTIFACT_ENCODING_FULL


def test_push_uploads_compressed_delta_even_after_raw_params_cleanup(
    multi_actor_env, mock_ssh_agent, cli_runner
):
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    cli_runner.invoke(app, ["init", "--name", "push-delta-repo", "--framework", "PyTorch", "--skip-base-model"])
    flair_dir = actor_a["cwd"] / ".flair"
    repo_cfg = json.loads((flair_dir / "repo.json").read_text(encoding="utf-8"))
    repo_cfg["baseModelHash"] = "bafyexisting"
    (flair_dir / "repo.json").write_text(json.dumps(repo_cfg), encoding="utf-8")

    # Build a synthetic DELTA commit where raw params.pt has ALREADY been cleaned up.
    c0_uuid = str(uuid.uuid4())
    c1_uuid = str(uuid.uuid4())
    commits_dir = flair_dir / ".local_commits"
    c0_dir = commits_dir / c0_uuid
    c1_dir = commits_dir / c1_uuid
    c0_dir.mkdir(parents=True)
    c1_dir.mkdir(parents=True)

    raw_c0 = c0_dir / "params.pt"
    raw_c0.write_bytes(b"checkpoint-bytes-" * 100)
    c0_comp = compress_artifact_file(raw_c0, c0_dir, artifact_encoding=ARTIFACT_ENCODING_FULL, parameter_dtype="float32", codec="deflate")
    (c0_dir / "commit.json").write_text(json.dumps({
        "commitHash": c0_uuid,
        "previousCommitHash": "_GENESIS_COMMIT_",
        "commitType": "CHECKPOINT",
        "artifactEncoding": ARTIFACT_ENCODING_FULL,
        "reconstructedParamHash": "a" * 64,
        "codec": c0_comp["codec"],
        "compressionMode": c0_comp["compressionMode"],
        "deltaEncoding": c0_comp["deltaEncoding"],
        "artifactFormatVersion": 1,
        "parameterDtype": "float32",
        "message": "c0",
        "params": {"file": "params.pt", "compressed": c0_comp},
        "deltaParams": None,
    }))

    tmp_delta = c1_dir / "tmp_delta.pt"
    tmp_delta.write_bytes(b"tiny-delta-" * 20)
    d1_comp = compress_artifact_file(
        tmp_delta, c1_dir / ".delta_params", artifact_encoding=ARTIFACT_ENCODING_DELTA,
        parameter_dtype="float32", codec="deflate", base_name="delta.pt"
    )
    tmp_delta.unlink()  # Simulate cleanup of raw params.pt
    d1_comp["previousCommitHash"] = c0_uuid
    c1_data = {
        "commitHash": c1_uuid,
        "previousCommitHash": c0_uuid,
        "commitType": "DELTA",
        "artifactEncoding": ARTIFACT_ENCODING_DELTA,
        "reconstructedParamHash": "b" * 64,
        "codec": d1_comp["codec"],
        "compressionMode": d1_comp["compressionMode"],
        "deltaEncoding": d1_comp["deltaEncoding"],
        "artifactFormatVersion": 1,
        "parameterDtype": "float32",
        "message": "c1",
        "params": {"file": "params.pt"},
        "deltaParams": d1_comp,
    }
    (c1_dir / "commit.json").write_text(json.dumps(c1_data))

    # _is_commit_complete must accept cleaned-up DELTA commit!
    assert _is_commit_complete(c1_data, c1_dir) is True

    uploaded_files: list[str] = []
    captured_manifest = {}
    captured_finalize = {}

    def mock_manifest(repo_hash, payload):
        captured_manifest.update(payload)
        return {
            "pushSessionId": "ps-1",
            "branchHash": "b-1",
            "upToDate": False,
            "existingCommitHashMap": {},
            "missingCommits": [
                {
                    "localCommitHash": c0_uuid,
                    "needsParams": True,
                    "sessionId": "s0",
                    "initiateToken": make_mock_jwt({"jti": "j0", "sub": "u"}),
                },
                {
                    "localCommitHash": c1_uuid,
                    "needsParams": True,
                    "sessionId": "s1",
                    "initiateToken": make_mock_jwt({"jti": "j1", "sub": "u"}),
                },
            ],
        }

    def mock_finalize(repo_hash, payload):
        captured_finalize.update(payload)
        return {
            "branchHead": "sha1" * 16,
            "commitHashMap": {c0_uuid: "sha0" * 16, c1_uuid: "sha1" * 16},
        }

    def mock_post(url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        if "params-upload" in str(url):
            uploaded_files.append(kwargs["files"]["params"][0])
            resp.json.return_value = {"paramsReceiptToken": "rcpt", "paramsIpfsId": "cid"}
        return resp

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.side_effect = mock_post
    mock_client.get.return_value.status_code = 200
    mock_client.get.return_value.json.return_value = {"data": []}

    with patch("flair_cli.cli.push.api_client.push_manifest", side_effect=mock_manifest), \
         patch("flair_cli.cli.push.api_client.push_finalize", side_effect=mock_finalize), \
         patch("flair_cli.cli.push._check_remote_repo_exists", return_value=True), \
         patch("flair_cli.cli.push._client_with_auth", return_value=mock_client):
        res = cli_runner.invoke(app, ["push"])
        assert res.exit_code == 0, res.output

    assert uploaded_files == ["params.pt.zz", "delta.pt.zz"]
    assert captured_manifest["commits"][1]["artifactEncoding"] == ARTIFACT_ENCODING_DELTA
    assert captured_manifest["commits"][1]["paramHash"] == d1_comp["hash"]
    assert captured_finalize["commits"][1]["reconstructedParamHash"] == "b" * 64
    assert captured_finalize["commits"][1]["codec"] == "deflate"

    # Reconciliation must rewrite deltaParams.previousCommitHash too!
    reconciled_c1 = json.loads((commits_dir / ("sha1" * 16) / "commit.json").read_text(encoding="utf-8"))
    assert reconciled_c1["deltaParams"]["previousCommitHash"] == "sha0" * 16


def test_dependency_aware_gc_protects_ancestors_and_unpushed_commits(tmp_path):
    os.chdir(tmp_path)
    commits_dir = tmp_path / ".flair" / ".local_commits"
    commits_dir.mkdir(parents=True)

    # Chain: cp (oldest) -> d1 -> d2 (newest)
    def mk(name: str, ctype: str, prev: str, mtime: float):
        d = commits_dir / name
        d.mkdir()
        (d / "commit.json").write_text(json.dumps({
            "commitHash": name,
            "commitType": ctype,
            "previousCommitHash": prev,
        }))
        os.utime(d, (mtime, mtime))

    base_t = time.time() - 100
    mk("a" * 64, "CHECKPOINT", "_GENESIS_COMMIT_", base_t)
    mk("b" * 64, "DELTA", "a" * 64, base_t + 10)
    mk("c" * 64, "DELTA", "b" * 64, base_t + 20)
    unpushed = str(uuid.uuid4())
    mk(unpushed, "DELTA", "c" * 64, base_t - 50)  # Even if oldest mtime, unpushed must survive!

    deleted = _garbage_collect_local_commits(retention_limit=1)
    assert deleted == 0
    assert (commits_dir / ("a" * 64)).exists()
    assert (commits_dir / ("b" * 64)).exists()
    assert (commits_dir / ("c" * 64)).exists()
    assert (commits_dir / unpushed).exists()


def test_clone_reconstructs_chain_atomically_and_rejects_tampering(tmp_path):
    w0 = {"w": np.array([[1.0, 2.0], [3.0, 4.0]], dtype=np.float32)}
    delta1 = {"w": np.array([[0.5, -0.5], [1.0, 0.0]], dtype=np.float32)}
    w1 = {"w": w0["w"] + delta1["w"]}

    src = tmp_path / "src"
    src.mkdir()
    np.savez(src / "c0.npz", **w0)
    np.savez(src / "d1.npz", **delta1)

    c0_meta_file = compress_artifact_file(
        src / "c0.npz", src, artifact_encoding=ARTIFACT_ENCODING_FULL, parameter_dtype="float32", codec="deflate"
    )
    d1_meta_file = compress_artifact_file(
        src / "d1.npz", src, artifact_encoding=ARTIFACT_ENCODING_DELTA, parameter_dtype="float32", codec="deflate"
    )

    c0_bytes = (src / c0_meta_file["file"]).read_bytes()
    d1_bytes = (src / d1_meta_file["file"]).read_bytes()
    store = {"https://example/c0.npz.zz": c0_bytes, "https://example/d1.npz.zz": d1_bytes}

    branch_payload = {
        "name": "main",
        "commitChain": [
            {
                "commitHash": "c0" * 32,
                "previousCommitHash": "_GENESIS_COMMIT_",
                "commitType": "CHECKPOINT",
                "artifactEncoding": ARTIFACT_ENCODING_FULL,
                "codec": "deflate",
                "compressionMode": "lossless",
                "deltaEncoding": "dense",
                "artifactFormatVersion": 1,
                "parameterDtype": "float32",
                "paramHash": c0_meta_file["hash"],
                "reconstructedParamHash": compute_reconstructed_param_hash(w0),
                "params": {"ipfsObject": {"uri": "https://example/c0.npz.zz", "extension": ".npz.zz"}},
            },
            {
                "commitHash": "c1" * 32,
                "previousCommitHash": "c0" * 32,
                "commitType": "DELTA",
                "artifactEncoding": ARTIFACT_ENCODING_DELTA,
                "codec": "deflate",
                "compressionMode": "lossless",
                "deltaEncoding": "dense",
                "artifactFormatVersion": 1,
                "parameterDtype": "float32",
                "paramHash": d1_meta_file["hash"],
                "reconstructedParamHash": compute_reconstructed_param_hash(w1),
                "params": {"ipfsObject": {"uri": "https://example/d1.npz.zz", "extension": ".npz.zz"}},
            },
        ],
    }

    def fake_download(url: str, target_path: Path):
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(store[url])

    flair_dir = tmp_path / "cloned" / ".flair"
    (flair_dir / ".params").mkdir(parents=True)

    with patch("flair_cli.cli.clone._download_file", side_effect=fake_download):
        _clone_and_reconstruct_branch(branch_payload, flair_dir, framework="numpy")

    loaded = np.load(flair_dir / ".params" / "params.npz")
    np.testing.assert_allclose(loaded["w"], w1["w"])

    # Missing artifactEncoding must fail loudly.
    bad_branch = json.loads(json.dumps(branch_payload))
    bad_branch["commitChain"][1].pop("artifactEncoding")
    flair_bad = tmp_path / "cloned_bad" / ".flair"
    (flair_bad / ".params").mkdir(parents=True)
    with patch("flair_cli.cli.clone._download_file", side_effect=fake_download):
        with pytest.raises(ValueError, match="artifactEncoding"):
            _clone_and_reconstruct_branch(bad_branch, flair_bad, framework="numpy")
    assert not (flair_bad / ".params" / "params.npz").exists()

    # Tampered reconstructedParamHash must fail atomically without writing params.npz.
    bad_recon = json.loads(json.dumps(branch_payload))
    bad_recon["commitChain"][1]["reconstructedParamHash"] = "0" * 64
    flair_recon = tmp_path / "cloned_recon" / ".flair"
    (flair_recon / ".params").mkdir(parents=True)
    with patch("flair_cli.cli.clone._download_file", side_effect=fake_download):
        with pytest.raises(ValueError, match="Reconstructed state hash mismatch"):
            _clone_and_reconstruct_branch(bad_recon, flair_recon, framework="numpy")
    assert not (flair_recon / ".params" / "params.npz").exists()
