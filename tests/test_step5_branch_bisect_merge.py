"""Tests for Step 5: flair branch <name> <commit>, non-destructive flair bisect, and flair merge branch."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.audit_log import read_audit_log, verify_audit_log
from flair_cli.cli.utils.commit_signing import (
    LocalDiskSSHKey,
    SSHAgentIdentity,
    _compute_fingerprint_from_blob,
    _normalize_public_key_blob,
)
from flair_cli.cli.utils.key_store import trust_public_key
from flair_cli.main import app


def _make_ssh_identity(tmp_path: Path, name: str = "alice") -> tuple[SSHAgentIdentity, Path]:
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


def _commit_weights(cli_runner, model_path: Path, state_dict: dict, msg: str, identity: SSHAgentIdentity, flair_dir: Path, classes: str = "a,b") -> dict:
    torch.save(state_dict, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", classes]).exit_code == 0
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[identity]):
        res = cli_runner.invoke(app, ["commit", "-m", msg])
    assert res.exit_code == 0, res.output
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    return json.loads((flair_dir / ".local_commits" / head["latestCommitHash"] / "commit.json").read_text(encoding="utf-8"))


def test_branch_from_commit_and_manual_and_auto_bisect(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    alice, alice_pub = _make_ssh_identity(tmp_path)

    assert cli_runner.invoke(app, ["init", "--name", "bisect-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0
    flair_dir = actor["cwd"] / ".flair"
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")
    model_path = actor["cwd"] / "model.pt"

    # 4 commits with descending scores: c1=1.0, c2=0.95, c3=0.6 (first bad!), c4=0.4
    c1 = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 1.0)}, "c1 good", alice, flair_dir)
    c2 = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 0.95)}, "c2 good", alice, flair_dir)
    c3 = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 0.60)}, "c3 bad", alice, flair_dir)
    c4 = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 0.40)}, "c4 bad", alice, flair_dir)

    head_before = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]

    # Branch from arbitrary historical commit
    res_br = cli_runner.invoke(app, ["branch", "from-c2", c2["commitHash"]])
    assert res_br.exit_code == 0, res_br.output
    branches = json.loads((flair_dir / "branches.json").read_text(encoding="utf-8"))
    assert any(b["name"] == "from-c2" and b["latestCommitHash"] == c2["commitHash"] for b in branches)

    # Reject unknown start ref
    assert cli_runner.invoke(app, ["branch", "bad-br", "nonexistent-ref"]).exit_code == 1

    # Automated bisect using evaluator
    ds = tmp_path / "ds"
    ds.mkdir()
    (ds / "data.csv").write_bytes(b"a,b\n1,2\n")
    script = tmp_path / "eval_score.py"
    script.write_text(
        "import torch\n"
        "def evaluate(model_path, dataset_path, seed):\n"
        "    sd = torch.load(model_path, map_location='cpu', weights_only=True)\n"
        "    return {'accuracy': float(sd['w'].mean().item())}\n",
        encoding="utf-8",
    )
    assert cli_runner.invoke(
        app,
        ["eval", "register", "--name", "score-v1", "--script", str(script), "--dataset", str(ds), "--metric", "accuracy:higher"],
    ).exit_code == 0

    assert cli_runner.invoke(app, ["bisect", "start", "--good", c1["commitHash"], "--bad", c4["commitHash"]]).exit_code == 0
    res_run = cli_runner.invoke(
        app,
        ["bisect", "run", "--eval", "score-v1", "--dataset", str(ds), "--min", "accuracy=0.80", "--allow-unsandboxed"],
    )
    assert res_run.exit_code == 0, res_run.output
    assert c3["commitHash"][:12] in res_run.output
    assert cli_runner.invoke(app, ["bisect", "reset"]).exit_code == 0
    assert not (flair_dir / ".bisect.json").exists()

    # Non-destructive check: HEAD did not move!
    head_after = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]
    assert head_before == head_after


def test_merge_branch_weighted_average_dry_run_and_incompatibility(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    alice, alice_pub = _make_ssh_identity(tmp_path)

    assert cli_runner.invoke(app, ["init", "--name", "merge-br-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0
    flair_dir = actor["cwd"] / ".flair"
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")
    model_path = actor["cwd"] / "model.pt"

    # Base commit on main
    base = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 1.0), "steps": torch.tensor(10)}, "base", alice, flair_dir)

    # Create partner branch from base
    assert cli_runner.invoke(app, ["branch", "partner", base["commitHash"]]).exit_code == 0
    assert cli_runner.invoke(app, ["checkout", "partner"]).exit_code == 0
    partner = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 3.0), "steps": torch.tensor(20)}, "partner tip", alice, flair_dir)

    # Record partner tip in branches.json so main can merge it
    branches = json.loads((flair_dir / "branches.json").read_text(encoding="utf-8"))
    for b in branches:
        if b["name"] == "partner":
            b["latestCommitHash"] = partner["commitHash"]
    (flair_dir / "branches.json").write_text(json.dumps(branches, indent=2), encoding="utf-8")

    # Switch back to main and commit w=1.0 -> 2.0 (Wait: set main tip directly via commit on base)
    assert cli_runner.invoke(app, ["checkout", "main"]).exit_code == 0
    # Ensure HEAD points to base before committing on main
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    head["latestCommitHash"] = base["commitHash"]
    head["previousCommit"] = base["commitHash"]
    (flair_dir / "HEAD").write_text(json.dumps(head, indent=2), encoding="utf-8")
    main_tip = _commit_weights(cli_runner, model_path, {"w": torch.full((4, 4), 1.0), "steps": torch.tensor(15)}, "main tip", alice, flair_dir)

    # Dry-run writes nothing
    res_dry = cli_runner.invoke(app, ["merge", "branch", "partner", "--weights", "main:0.7,partner:0.3", "--dry-run"])
    assert res_dry.exit_code == 0, res_dry.output
    assert json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"] == main_tip["commitHash"]

    # Real weighted merge: 0.7 * 1.0 + 0.3 * 3.0 = 1.6; non-float buffer 'steps' stays 15
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[alice]):
        res_merge = cli_runner.invoke(app, ["merge", "branch", "partner", "--weights", "main:0.7,partner:0.3", "-m", "70/30 blend"])
    assert res_merge.exit_code == 0, res_merge.output

    merged_hash = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]
    merged_dir = flair_dir / ".local_commits" / merged_hash
    merged_meta = json.loads((merged_dir / "commit.json").read_text(encoding="utf-8"))
    assert merged_meta["commitType"] == "CHECKPOINT"
    assert set(merged_meta["mergedParentHashes"]) == {main_tip["commitHash"], partner["commitHash"]}
    assert merged_meta["metadata"]["mergeStrategy"] == "weighted-branch"

    sd = torch.load(merged_dir / merged_meta["params"]["file"], map_location="cpu", weights_only=True)
    assert torch.allclose(sd["w"], torch.full((4, 4), 1.6), atol=1e-5)
    assert int(sd["steps"].item()) == 15

    # Passes flair verify & audit log records merge.branch
    assert cli_runner.invoke(app, ["verify"]).exit_code == 0
    ok_log, _, _ = verify_audit_log(flair_dir)
    assert ok_log
    assert "merge.branch" in [e["event"] for e in read_audit_log(flair_dir)]

    # Incompatible architecture/class-space branch is rejected
    assert cli_runner.invoke(app, ["branch", "incompat", base["commitHash"]]).exit_code == 0
    assert cli_runner.invoke(app, ["checkout", "incompat"]).exit_code == 0
    incompat = _commit_weights(cli_runner, model_path, {"w": torch.full((8, 8), 2.0)}, "incompat", alice, flair_dir)
    branches = json.loads((flair_dir / "branches.json").read_text(encoding="utf-8"))
    for b in branches:
        if b["name"] == "incompat":
            b["latestCommitHash"] = incompat["commitHash"]
    (flair_dir / "branches.json").write_text(json.dumps(branches, indent=2), encoding="utf-8")
    assert cli_runner.invoke(app, ["checkout", "main"]).exit_code == 0
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    head["latestCommitHash"] = merged_hash
    head["previousCommit"] = merged_hash
    (flair_dir / "HEAD").write_text(json.dumps(head, indent=2), encoding="utf-8")
    res_bad = cli_runner.invoke(app, ["merge", "branch", "incompat", "--dry-run"])
    assert res_bad.exit_code == 1
    assert "Incompatible" in res_bad.output
