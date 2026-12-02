"""
Tests for ADR 0006: Local-First Base Model Staging & Push Manifest Handshake Integration.

Covers:
1. Offline staging survival across `flair remote add`.
2. Mandatory Base Model enforcement on first commit (commit reminder, CLI pre-flight block, backend 400).
3. Full atomic tokenized handshake: /push/manifest -> /push/basemodel-upload -> /push/finalize + disk cleanup.
4. Owner/Admin RBAC enforcement via backend 403 (exit code 2, zero fallback to seqpush, zero binary upload).
5. First-commit-only enforcement: multi-commit first push succeeds; subsequent commit cannot upload base model (local + 409).
6. Retry-resume idempotency: skipped re-upload when cached receiptToken is returned by /push/manifest.
7. `flair seqpush` refusal when a base model is staged locally.
8. `flair init` interactive local base model staging prompt.
"""
import json
import os
from pathlib import Path
from unittest.mock import MagicMock, patch
import httpx
import pytest

from flair_cli.main import app
from tests.conftest import make_mock_jwt

pytestmark = pytest.mark.command


def _stage_commit(cwd: Path, dummy_pytorch_model, cli_runner, filename: str = "model.pt", msg: str = "Commit"):
    model_path = cwd / filename
    dummy_pytorch_model(model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", filename, "--classes", "cat,dog"]).exit_code == 0
    assert cli_runner.invoke(app, ["zkp", "create", "--model", filename]).exit_code == 0
    res = cli_runner.invoke(app, ["commit", "-m", msg])
    assert res.exit_code == 0, f"commit failed: {res.output}"
    return res


def test_genesis_commit_reminds_and_push_blocks_without_basemodel(
    multi_actor_env,
    mock_backend,
    mock_ssh_agent,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """Genesis commit reminds user to stage base model; first push fails fast without one."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    assert cli_runner.invoke(app, ["init", "--name", "bm-required-repo", "--skip-base-model"]).exit_code == 0

    res_commit = _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, msg="Genesis without BM")
    assert "mandatorily requires a base model" in res_commit.output.lower()
    assert "flair basemodel add" in res_commit.output

    # flair status surfaces missing base model
    res_status = cli_runner.invoke(app, ["status"])
    assert res_status.exit_code == 0
    assert "base model: missing" in res_status.output.lower()

    # Push must fail fast before any manifest/upload calls
    res_push = cli_runner.invoke(app, ["push"])
    assert res_push.exit_code == 1
    assert "first commit mandatorily requires a base model" in res_push.output.lower()
    assert len(mock_backend.received_manifest_payloads) == 0


def test_atomic_basemodel_handshake_and_cleanup(
    multi_actor_env,
    mock_backend,
    mock_ssh_agent,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """Full 4-phase atomic push: manifest -> basemodel-upload -> finalize -> PUSHED + staged copy deleted."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    assert cli_runner.invoke(app, ["init", "--name", "bm-atomic-repo", "--skip-base-model"]).exit_code == 0
    _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, msg="Genesis commit")

    # Flexible ordering: stage base model AFTER creating genesis commit, BEFORE remote add
    res_bm = cli_runner.invoke(app, ["basemodel", "add", "model.pt"])
    assert res_bm.exit_code == 0
    flair_dir = actor_a["cwd"] / ".flair"
    assert (flair_dir / ".basemodel" / "model.pt").exists()

    # Link remote — must preserve staged basemodel.json!
    res_remote = cli_runner.invoke(app, ["remote", "add", "origin", mock_backend.repo_hash])
    assert res_remote.exit_code == 0
    assert (flair_dir / "basemodel.json").exists()
    assert (flair_dir / ".basemodel" / "model.pt").exists()

    # Push atomically
    res_push = cli_runner.invoke(app, ["push"])
    assert res_push.exit_code == 0, f"Push failed: {res_push.output}"
    assert "Push complete!" in res_push.output

    # Verify manifest included baseModel descriptor
    assert len(mock_backend.received_manifest_payloads) == 1
    bm_desc = mock_backend.received_manifest_payloads[0].get("baseModel")
    assert bm_desc is not None
    assert bm_desc["fileName"] == "model.pt"
    assert bm_desc["fileExtension"] == ".pt"
    assert len(bm_desc["sha256"]) == 64

    # Verify dedicated basemodel-upload endpoint was called once
    assert mock_backend.basemodel_upload_calls == 1

    # Verify finalize received baseModelReceiptToken and persisted baseModelHash atomically
    assert len(mock_backend.received_finalize_payloads) == 1
    assert mock_backend.received_finalize_payloads[0].get("baseModelReceiptToken")
    assert mock_backend.base_model_cid is not None
    assert len(mock_backend.branches["main"]["commits"]) == 1

    # Verify local basemodel.json transitioned to PUSHED and temporary staged copy was cleaned up
    bm_meta = json.loads((flair_dir / "basemodel.json").read_text(encoding="utf-8"))
    assert bm_meta["status"] == "PUSHED"
    assert bm_meta["cid"] == mock_backend.base_model_cid
    assert not (flair_dir / ".basemodel").exists()

    # Subsequent attempt to add a base model must fail locally (immutable + pushed commits exist)
    res_second_bm = cli_runner.invoke(app, ["basemodel", "add", "model.pt", "--force"])
    assert res_second_bm.exit_code == 1
    assert "immutable" in res_second_bm.output.lower()


def test_multi_commit_first_push_with_basemodel_succeeds(
    multi_actor_env,
    mock_backend,
    mock_ssh_agent,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """Admin can create 2 offline commits starting at genesis and push both with the staged Base Model."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    assert cli_runner.invoke(app, ["init", "--name", "multi-genesis-repo", "--skip-base-model"]).exit_code == 0
    _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, filename="m1.pt", msg="Genesis commit 1")
    _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, filename="m2.pt", msg="Followup commit 2")
    assert cli_runner.invoke(app, ["basemodel", "add", "m1.pt"]).exit_code == 0

    res_push = cli_runner.invoke(app, ["push"])
    assert res_push.exit_code == 0, f"Multi-commit genesis push failed: {res_push.output}"
    assert mock_backend.base_model_cid is not None
    assert len(mock_backend.branches["main"]["commits"]) == 2
    assert len(mock_backend.received_finalize_payloads[0]["commits"]) == 2


def test_backend_403_non_admin_halts_manifest_without_seqpush_fallback(
    multi_actor_env,
    mock_backend,
    mock_ssh_agent,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """Non-admin pushing a staged base model gets rejected with exit code 2 by backend 403, no upload/fallback."""
    actor_b = multi_actor_env["actor_b"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_b["config"])
    os.chdir(actor_b["cwd"])

    # Actor B initializes locally (so repo.json lists Actor B locally, bypassing offline pre-check)
    assert cli_runner.invoke(app, ["init", "--name", "unauthorized-push", "--skip-base-model"]).exit_code == 0
    _stage_commit(actor_b["cwd"], dummy_pytorch_model, cli_runner, msg="Contributor genesis attempt")
    assert cli_runner.invoke(app, ["basemodel", "add", "model.pt"]).exit_code == 0

    # Backend belongs to Actor A -> POST /push/manifest returns 403 Forbidden
    res_push = cli_runner.invoke(app, ["push"])
    assert res_push.exit_code == 2, f"Expected exit 2, got {res_push.exit_code}: {res_push.output}"
    assert "403" in res_push.output
    assert "owner or an admin" in res_push.output.lower()
    # Must NOT have uploaded any base model bytes or fallen back to seqpush
    assert mock_backend.basemodel_upload_calls == 0
    assert mock_backend.base_model_cid is None


def test_backend_409_rejects_basemodel_on_non_empty_repo(
    multi_actor_env,
    mock_backend,
    mock_ssh_agent,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """If remote repo already has a commit, backend 409 rejects any staged base model without uploading bytes."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    assert cli_runner.invoke(app, ["init", "--name", "non-empty-repo", "--skip-base-model"]).exit_code == 0
    _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, msg="Late genesis attempt")
    assert cli_runner.invoke(app, ["basemodel", "add", "model.pt"]).exit_code == 0

    # Simulate another commit already on backend (without local REMOTE_HEAD)
    mock_backend.commits["sha-existing-1"] = {"commitHash": "sha-existing-1"}
    mock_backend.branches["main"]["commits"].append("sha-existing-1")

    res_push = cli_runner.invoke(app, ["push"])
    assert res_push.exit_code == 1
    assert mock_backend.basemodel_upload_calls == 0
    assert mock_backend.base_model_cid is None


def test_retry_resume_skips_reuploading_basemodel(
    multi_actor_env,
    mock_backend,
    mock_ssh_agent,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """If finalize fails after basemodel-upload, retrying push reuses cached receiptToken and skips re-upload."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    assert cli_runner.invoke(app, ["init", "--name", "retry-bm-repo", "--skip-base-model"]).exit_code == 0
    _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, msg="Genesis retry test")
    assert cli_runner.invoke(app, ["basemodel", "add", "model.pt"]).exit_code == 0

    # Force first finalize call to fail with HTTP 500 after basemodel-upload already succeeded
    original_post = mock_backend.handle_post
    finalize_attempts = {"count": 0}

    def fail_first_finalize(url, *args, **kwargs):
        if "push/finalize" in str(url) and finalize_attempts["count"] == 0:
            finalize_attempts["count"] += 1
            return mock_backend._make_error_resp(500, "Transient finalize failure")
        return original_post(url, *args, **kwargs)

    with patch.object(mock_backend, "handle_post", side_effect=fail_first_finalize):
        # Need to also patch the already-bound mock client post side_effect
        pass

    # Directly test via mocking api_client.push_finalize failing once
    from flair_cli.api import push as push_api
    real_finalize = push_api.push_finalize
    fail_once = {"failed": False}

    def flaky_finalize(repo_hash, payload):
        if not fail_once["failed"]:
            fail_once["failed"] = True
            err_resp = MagicMock()
            err_resp.status_code = 500
            raise httpx.HTTPStatusError("Transient error", request=MagicMock(), response=err_resp)
        return real_finalize(repo_hash, payload)

    with patch("flair_cli.cli.push.api_client.push_finalize", side_effect=flaky_finalize):
        # Attempt 1: uploads base model, fails at finalize -> baseModelHash NOT persisted yet!
        res_1 = cli_runner.invoke(app, ["push"])
        assert res_1.exit_code != 0
        assert mock_backend.basemodel_upload_calls == 1
        assert mock_backend.base_model_cid is None
        assert (actor_a["cwd"] / ".flair" / ".basemodel" / "model.pt").exists()

        # Attempt 2: manifest returns needsUpload=False + cached receiptToken -> skips basemodel-upload!
        res_2 = cli_runner.invoke(app, ["push"])
        assert res_2.exit_code == 0, f"Retry push failed: {res_2.output}"
        assert mock_backend.basemodel_upload_calls == 1  # Still 1 — NOT re-uploaded!
        assert mock_backend.base_model_cid is not None
        assert not (actor_a["cwd"] / ".flair" / ".basemodel").exists()


def test_seqpush_rejects_pending_staged_basemodel(
    multi_actor_env,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """flair seqpush fails fast with actionable message if a staged base model is pending."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    assert cli_runner.invoke(app, ["init", "--name", "seqpush-guard-repo", "--skip-base-model"]).exit_code == 0
    _stage_commit(actor_a["cwd"], dummy_pytorch_model, cli_runner, msg="Genesis")
    assert cli_runner.invoke(app, ["basemodel", "add", "model.pt"]).exit_code == 0

    res = cli_runner.invoke(app, ["seqpush"])
    assert res.exit_code == 1
    normalized_output = " ".join(res.output.lower().split())
    assert "flair push" in normalized_output


def test_init_prompts_and_stages_detected_basemodel_offline(
    multi_actor_env,
    dummy_pytorch_model,
    cli_runner,
):
    """flair init detects a model file and interactively stages it locally offline."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    dummy_pytorch_model(actor_a["cwd"] / "founding_model.pt")

    res_init = cli_runner.invoke(app, ["init", "--name", "init-stage-repo"], input="y\n")
    assert res_init.exit_code == 0, f"Init failed: {res_init.output}"
    assert "staged locally" in res_init.output.lower()

    flair_dir = actor_a["cwd"] / ".flair"
    assert (flair_dir / ".basemodel" / "founding_model.pt").exists()
    bm_meta = json.loads((flair_dir / "basemodel.json").read_text(encoding="utf-8"))
    assert bm_meta["status"] == "STAGED"
    assert bm_meta["fileName"] == "founding_model.pt"
