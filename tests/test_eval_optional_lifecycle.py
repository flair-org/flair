"""Regression tests ensuring flair eval and sandboxing are strictly optional."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.commit_signing import (
    LocalDiskSSHKey,
    SSHAgentIdentity,
    _compute_fingerprint_from_blob,
    _normalize_public_key_blob,
)
from flair_cli.cli.utils.governance_store import check_push_policy
from flair_cli.cli.utils.key_store import trust_public_key
from flair_cli.main import app


def _make_ssh_identity(tmp_path: Path, name: str) -> tuple[SSHAgentIdentity, Path]:
    priv = Ed25519PrivateKey.generate()
    priv_bytes = priv.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.OpenSSH,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pub_bytes = priv.public_key().public_bytes(
        encoding=serialization.Encoding.OpenSSH,
        format=serialization.PublicFormat.OpenSSH,
    )
    key_path = tmp_path / name
    pub_path = tmp_path / f"{name}.pub"
    key_path.write_bytes(priv_bytes)
    pub_path.write_bytes(pub_bytes + b"\n")
    local_key = LocalDiskSSHKey(key_path)
    blob = local_key.asbytes()
    return (
        SSHAgentIdentity(
            agent_key=local_key,
            public_key_openssh=_normalize_public_key_blob(blob),
            fingerprint=_compute_fingerprint_from_blob(blob),
        ),
        pub_path,
    )


def test_non_eval_commands_do_not_import_eval_cmd():
    cli_dir = Path(__file__).resolve().parent.parent / "flair_cli" / "cli"
    for filename in ("merge.py", "audit_cmd.py", "bisect_cmd.py"):
        content = (cli_dir / filename).read_text(encoding="utf-8")
        assert "from .eval_cmd import" not in content, f"{filename} should not import from eval_cmd.py"


def test_full_core_lifecycle_works_without_eval_or_sandbox(cli_runner, multi_actor_env, tmp_path: Path):
    admin = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(admin["config"])
    os.chdir(admin["cwd"])
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    bob, bob_pub = _make_ssh_identity(tmp_path, "bob")

    assert cli_runner.invoke(app, ["init", "--name", "no-eval-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0
    flair_dir = admin["cwd"] / ".flair"
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")
    trust_public_key(flair_dir, bob_pub.read_text(encoding="utf-8"), label="Bob")

    model_path = admin["cwd"] / "model.pt"
    torch.save({"w": torch.full((4, 4), 1.0)}, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
    assert cli_runner.invoke(app, ["metrics", "set", "--accuracy", "0.91"]).exit_code == 0
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[alice]):
        assert cli_runner.invoke(app, ["commit", "-m", "v1 no eval"]).exit_code == 0

    head_h = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]
    c_data = json.loads((flair_dir / ".local_commits" / head_h / "commit.json").read_text(encoding="utf-8"))

    # Zero eval files exist anywhere in repo
    assert not (flair_dir / "evals").exists()

    # Core commands all work without eval or sandbox
    assert cli_runner.invoke(app, ["verify"]).exit_code == 0
    with patch("flair_cli.cli.utils.governance_store.load_ssh_agent_identities", return_value=[bob]):
        assert cli_runner.invoke(app, ["review", "approve", "HEAD", "-m", "approved without eval"]).exit_code == 0
        assert cli_runner.invoke(app, ["tag", "v1", "HEAD", "--sign"]).exit_code == 0
    assert cli_runner.invoke(app, ["branch", "side", head_h]).exit_code == 0
    assert cli_runner.invoke(app, ["log"]).exit_code == 0

    # Push policy passes by default with no evals
    ok_push, reason_push = check_push_policy(flair_dir, [(c_data, flair_dir / ".local_commits" / head_h)], "main")
    assert ok_push, reason_push

    # flair status hides Evaluated line when repo does not use flair eval
    res_status = cli_runner.invoke(app, ["status"])
    assert res_status.exit_code == 0
    assert "Evaluated:" not in res_status.output

    # flair audit returns WARN (2) clarifying eval is optional when require_eval is false
    res_audit = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(tmp_path / "pack_opt")])
    assert res_audit.exit_code == 2
    assert "optional" in res_audit.output.lower()

    # Setting require_eval: true flips audit to FAIL (1) and makes status show Evaluated: ✗
    (flair_dir / "policy.yaml").write_text("require_eval: true\n", encoding="utf-8")
    res_status_req = cli_runner.invoke(app, ["status"])
    assert "Evaluated: ✗" in res_status_req.output
    res_audit_req = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(tmp_path / "pack_req")])
    assert res_audit_req.exit_code == 1
