import json
import os
from pathlib import Path
from unittest.mock import patch

from flair_cli.main import app


def test_admin_can_upload_base_model_first_time(
    multi_actor_env,
    dummy_pytorch_model,
    cli_runner,
):
    """Admin can stage a base model locally before the first push with zero network calls."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    res_init = cli_runner.invoke(app, ["init", "--name", "immutability-repo", "--framework", "PyTorch", "--skip-base-model"])
    assert res_init.exit_code == 0

    base_model_path = actor_a["cwd"] / "base_model.pt"
    dummy_pytorch_model(base_model_path)

    with patch("flair_cli.cli.basemodel.api_client.upload_base_model") as mock_upload:
        res_add = cli_runner.invoke(app, ["basemodel", "add", "base_model.pt", "--force"])
        assert res_add.exit_code == 0, f"Output: {res_add.output}"
        assert "staged locally" in res_add.output.lower()
        mock_upload.assert_not_called()

    bm_meta = json.loads((actor_a["cwd"] / ".flair" / "basemodel.json").read_text(encoding="utf-8"))
    assert bm_meta["status"] == "STAGED"
    assert bm_meta["fileName"] == "base_model.pt"


def test_base_model_is_immutable_cannot_be_overwritten(
    multi_actor_env,
    dummy_pytorch_model,
    cli_runner,
):
    """Once pushed, base model is strictly immutable and cannot be overwritten locally."""
    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    flair_dir = actor_a["cwd"] / ".flair"
    flair_dir.mkdir(parents=True, exist_ok=True)
    (flair_dir / "repo.json").write_text(
        json.dumps(
            {
                "hash": "mock-repo-hash-111",
                "repoHash": "mock-repo-hash-111",
                "ownerAddress": actor_a["wallet"],
                "adminIds": [actor_a["wallet"]],
                "baseModelHash": "bafyexistingcid",
            }
        ),
        encoding="utf-8",
    )

    base_model_path = actor_a["cwd"] / "base_model_v2.pt"
    dummy_pytorch_model(base_model_path)

    res_add = cli_runner.invoke(app, ["basemodel", "add", "base_model_v2.pt", "--force"])
    assert res_add.exit_code != 0
    assert "immutable" in res_add.output.lower() or "already exists" in res_add.output.lower()


def test_non_admin_cannot_upload_base_model(
    multi_actor_env,
    dummy_pytorch_model,
    cli_runner,
):
    """Non-admin contributor is blocked locally with exit code 2 when repo metadata excludes them."""
    actor_b = multi_actor_env["actor_b"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_b["config"])
    os.chdir(actor_b["cwd"])

    flair_dir = actor_b["cwd"] / ".flair"
    flair_dir.mkdir(parents=True, exist_ok=True)
    (flair_dir / "repo.json").write_text(
        json.dumps(
            {
                "hash": "mock-repo-hash-111",
                "repoHash": "mock-repo-hash-111",
                "ownerAddress": multi_actor_env["actor_a"]["wallet"],
                "adminIds": ["0xSomeOtherAdmin"],
                "remote": "origin",
            }
        ),
        encoding="utf-8",
    )

    base_model_path = actor_b["cwd"] / "malicious_base_model.pt"
    dummy_pytorch_model(base_model_path)

    res_add = cli_runner.invoke(app, ["basemodel", "add", "malicious_base_model.pt", "--force"])
    assert res_add.exit_code == 2
    assert "Permission denied" in res_add.output


def test_non_admin_cannot_delete_base_model(
    multi_actor_env,
    cli_runner,
):
    actor_b = multi_actor_env["actor_b"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_b["config"])
    os.chdir(actor_b["cwd"])

    flair_dir = actor_b["cwd"] / ".flair"
    flair_dir.mkdir(parents=True, exist_ok=True)
    (flair_dir / "repo.json").write_text('{"hash": "mock-repo-hash-111", "repoHash": "mock-repo-hash-111"}')

    mock_repo = {
        "id": "repo-id",
        "hash": "mock-repo-hash-111",
        "ownerAddress": multi_actor_env["actor_a"]["wallet"],
        "adminIds": [],
    }

    with patch("flair_cli.cli.basemodel.api_client.get_repo_by_hash", return_value=mock_repo), \
         patch("flair_cli.cli.basemodel._check_base_model_exists", return_value=(True, "https://flair/existing.pt")):
        res_del = cli_runner.invoke(app, ["basemodel", "delete", "--yes"])
        assert res_del.exit_code == 2
        assert "Permission denied" in res_del.output
