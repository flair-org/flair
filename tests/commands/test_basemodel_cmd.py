"""
Tier 1 Command Test: flair basemodel
Tests offline local staging (add/check/delete), unpushed mutability, post-push immutability,
cached RBAC exit code 2, and remote download/delete.
"""
import json
import os
from pathlib import Path
from unittest.mock import patch
import pytest
from flair_cli.main import app

pytestmark = pytest.mark.command


def _setup_repo(cwd, cli_runner, mock_backend):
    res = cli_runner.invoke(app, ["init", "--name", mock_backend.repo_name, "--framework", "PyTorch", "--skip-base-model"])
    assert res.exit_code == 0


def test_basemodel_add_and_check(multi_actor_env, mock_backend, cli_runner, tmp_path):
    """flair basemodel add stages offline with zero HTTP calls; basemodel check reports STAGED."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])
    _setup_repo(actor_a["cwd"], cli_runner, mock_backend)

    mock_backend.base_model_url = None
    res_check = cli_runner.invoke(app, ["basemodel", "check"])
    assert res_check.exit_code == 0
    assert "no base model" in res_check.output.lower()

    model_file = actor_a["cwd"] / "initial_model.pt"
    model_file.write_bytes(b"dummy_pt_weights")

    # Stage base model offline — must NOT invoke legacy upload_base_model endpoint
    with patch("flair_cli.api.client.upload_base_model") as mock_direct_upload:
        res_add = cli_runner.invoke(app, ["basemodel", "add", str(model_file)])
        assert res_add.exit_code == 0, f"Output: {res_add.output}"
        assert "staged locally" in res_add.output.lower()
        mock_direct_upload.assert_not_called()

    flair_dir = actor_a["cwd"] / ".flair"
    assert (flair_dir / "basemodel.json").exists()
    assert (flair_dir / ".basemodel" / "initial_model.pt").exists()
    bm_meta = json.loads((flair_dir / "basemodel.json").read_text(encoding="utf-8"))
    assert bm_meta["status"] == "STAGED"
    assert bm_meta["fileName"] == "initial_model.pt"

    # Replacing an unpushed staged base model requires --force
    model_v2 = actor_a["cwd"] / "replacement_model.pt"
    model_v2.write_bytes(b"updated_weights")
    res_replace_no_force = cli_runner.invoke(app, ["basemodel", "add", str(model_v2)])
    assert res_replace_no_force.exit_code == 1
    assert "--force" in res_replace_no_force.output

    res_replace_force = cli_runner.invoke(app, ["basemodel", "add", str(model_v2), "--force"])
    assert res_replace_force.exit_code == 0
    assert (flair_dir / ".basemodel" / "replacement_model.pt").exists()
    assert not (flair_dir / ".basemodel" / "initial_model.pt").exists()

    # Check again: reports staged locally
    res_check2 = cli_runner.invoke(app, ["basemodel", "check"])
    assert res_check2.exit_code == 0
    assert "staged locally" in res_check2.output.lower()

    # Unstage offline with basemodel delete -y (zero remote delete calls)
    with patch("flair_cli.api.client.delete_base_model") as mock_remote_delete:
        res_unstage = cli_runner.invoke(app, ["basemodel", "delete", "-y"])
        assert res_unstage.exit_code == 0
        assert "unstaged" in res_unstage.output.lower()
        mock_remote_delete.assert_not_called()
    assert not (flair_dir / "basemodel.json").exists()


def test_basemodel_immutability_rejection(multi_actor_env, mock_backend, cli_runner):
    """Once a base model is PUSHED (or recorded on repo.json), basemodel add rejects overwriting."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])
    _setup_repo(actor_a["cwd"], cli_runner, mock_backend)

    # Mark repo as already having a pushed base model
    flair_dir = actor_a["cwd"] / ".flair"
    repo_data = json.loads((flair_dir / "repo.json").read_text(encoding="utf-8"))
    repo_data["baseModelHash"] = "bafyexistingimmutablecid"
    (flair_dir / "repo.json").write_text(json.dumps(repo_data), encoding="utf-8")

    model_file = actor_a["cwd"] / "second_model.pt"
    model_file.write_bytes(b"another_model_weights")

    res = cli_runner.invoke(app, ["basemodel", "add", str(model_file), "--force"])
    assert res.exit_code == 1
    assert "immutable" in res.output.lower()


def test_basemodel_rbac_non_admin_forbidden(multi_actor_env, mock_backend, cli_runner):
    """Non-admin contributor is rejected with exit code 2 when repo ownership excludes them."""
    actor_b = multi_actor_env["actor_b"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_b["config"])
    os.chdir(actor_b["cwd"])
    _setup_repo(actor_b["cwd"], cli_runner, mock_backend)

    # Simulate linked/cloned repo owned by Actor A (Actor B is contributor, not admin)
    flair_dir = actor_b["cwd"] / ".flair"
    repo_data = json.loads((flair_dir / "repo.json").read_text(encoding="utf-8"))
    repo_data["owner"] = multi_actor_env["actor_a"]["wallet"]
    repo_data["ownerAddress"] = multi_actor_env["actor_a"]["wallet"]
    repo_data["adminIds"] = [multi_actor_env["actor_a"]["wallet"]]
    repo_data["remote"] = "origin"
    (flair_dir / "repo.json").write_text(json.dumps(repo_data), encoding="utf-8")

    model_file = actor_b["cwd"] / "model.pt"
    model_file.write_bytes(b"dummy_weights")

    res = cli_runner.invoke(app, ["basemodel", "add", str(model_file)])
    assert res.exit_code == 2
    assert "permission denied" in res.output.lower()


def test_basemodel_download(multi_actor_env, mock_backend, cli_runner):
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])
    _setup_repo(actor_a["cwd"], cli_runner, mock_backend)

    mock_backend.base_model_url = "https://flair.mock/basemodel.pt"

    with patch("flair_cli.cli.basemodel.download_base_model", return_value=True):
        res = cli_runner.invoke(app, ["basemodel", "download"])
        assert res.exit_code == 0


def test_basemodel_delete(multi_actor_env, mock_backend, cli_runner):
    """Deleting an already-pushed remote base model retains admin remote deletion."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])
    _setup_repo(actor_a["cwd"], cli_runner, mock_backend)

    mock_backend.base_model_url = "https://flair.mock/basemodel.pt"
    mock_backend.base_model_cid = "QmExistingCid"

    res = cli_runner.invoke(app, ["basemodel", "delete", "-y"])
    assert res.exit_code == 0
    assert "deleted" in res.output.lower()
