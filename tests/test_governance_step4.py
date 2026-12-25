"""Tests for Step 4 (ADR 0014): flair review, flair tag, policy.yaml push checks, badges, audit log events."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.audit_log import read_audit_log, verify_audit_log
from flair_cli.cli.utils.commit_reconciliation import apply_commit_hash_reconciliation
from flair_cli.cli.utils.commit_signing import (
    LocalDiskSSHKey,
    SSHAgentIdentity,
    _compute_fingerprint_from_blob,
    _normalize_public_key_blob,
)
from flair_cli.cli.utils.governance_store import check_push_policy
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


def _init_repo_with_signed_commit(cli_runner, actor, identity: SSHAgentIdentity) -> tuple[Path, dict]:
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    assert cli_runner.invoke(app, ["init", "--name", "gov-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0

    model_path = actor["cwd"] / "model.pt"
    torch.save({"w": torch.full((4, 4), 1.0)}, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[identity]):
        res = cli_runner.invoke(app, ["commit", "-m", "candidate model"])
    assert res.exit_code == 0, res.output

    flair_dir = actor["cwd"] / ".flair"
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    c_data = json.loads((flair_dir / ".local_commits" / head["latestCommitHash"] / "commit.json").read_text(encoding="utf-8"))
    return flair_dir, c_data


def test_review_tag_policy_and_reconciliation(cli_runner, multi_actor_env, tmp_path: Path):
    admin = multi_actor_env["actor_a"]
    contributor = multi_actor_env["actor_b"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    bob, bob_pub = _make_ssh_identity(tmp_path, "bob")

    flair_dir, c_data = _init_repo_with_signed_commit(cli_runner, admin, alice)

    # Set policy: require signature, protected branch 'main', protected tag 'production'
    (flair_dir / "policy.yaml").write_text(
        "require_signature: true\n"
        "allow_self_approval: false\n"
        "protected_branches:\n"
        "  - main\n"
        "protected_tags:\n"
        "  - production\n",
        encoding="utf-8",
    )

    assert cli_runner.invoke(app, ["keys", "trust", str(alice_pub), "--label", "Alice"]).exit_code == 0
    assert cli_runner.invoke(app, ["keys", "trust", str(bob_pub), "--label", "Bob"]).exit_code == 0

    # Push policy blocks unsigned/unapproved protected branch
    ok, reason = check_push_policy(flair_dir, [(c_data, flair_dir / ".local_commits" / c_data["commitHash"])], "main")
    assert not ok and "APPROVED" in reason

    # Protected tag blocked before approval
    res_tag_blocked = cli_runner.invoke(app, ["tag", "production", "HEAD", "-m", "prod release"])
    assert res_tag_blocked.exit_code == 1
    assert "APPROVED" in res_tag_blocked.output

    # Review request
    res_req = cli_runner.invoke(app, ["review", "request", "HEAD", "-m", "Please validate"])
    assert res_req.exit_code == 0, res_req.output

    # Contributor cannot approve
    os.environ["FLAIR_CONFIG_DIR"] = str(contributor["config"])
    with patch("flair_cli.cli.utils.governance_store.load_ssh_agent_identities", return_value=[bob]):
        res_contrib = cli_runner.invoke(app, ["review", "approve", "HEAD", "-m", "not admin"])
    assert res_contrib.exit_code == 1
    assert "Admin" in res_contrib.output

    # Admin self-approval blocked (Alice signed commit and tries to approve with Alice's key)
    os.environ["FLAIR_CONFIG_DIR"] = str(admin["config"])
    with patch("flair_cli.cli.utils.governance_store.load_ssh_agent_identities", return_value=[alice]):
        res_self = cli_runner.invoke(app, ["review", "approve", "HEAD", "-m", "self lgtm"])
    assert res_self.exit_code == 1
    assert "Self-approval" in res_self.output

    # Admin approving with distinct signing key succeeds
    with patch("flair_cli.cli.utils.governance_store.load_ssh_agent_identities", return_value=[bob]):
        res_approve = cli_runner.invoke(app, ["review", "approve", "HEAD", "-m", "looks good"])
    assert res_approve.exit_code == 0, res_approve.output

    # Push policy now passes!
    ok_after, _ = check_push_policy(flair_dir, [(c_data, flair_dir / ".local_commits" / c_data["commitHash"])], "main")
    assert ok_after

    # Signed protected tag succeeds now, and moving requires --force
    with patch("flair_cli.cli.utils.governance_store.load_ssh_agent_identities", return_value=[bob]):
        res_tag_ok = cli_runner.invoke(app, ["tag", "production", "HEAD", "-m", "v1 prod", "--sign"])
        assert res_tag_ok.exit_code == 0, res_tag_ok.output
        assert cli_runner.invoke(app, ["tag", "production", "HEAD"]).exit_code == 1
        assert cli_runner.invoke(app, ["tag", "production", "HEAD", "--force", "--sign"]).exit_code == 0

    res_tag_list = cli_runner.invoke(app, ["tag", "--list"])
    assert res_tag_list.exit_code == 0
    assert "production" in res_tag_list.output

    # flair log & flair status display badges
    res_log = cli_runner.invoke(app, ["log"])
    assert res_log.exit_code == 0
    assert "signed" in res_log.output
    assert "approved" in res_log.output

    res_status = cli_runner.invoke(app, ["status"])
    assert res_status.exit_code == 0
    assert "Signed: ✓" in res_status.output

    # Audit log chain is intact and contains governance events
    ok_log, _, count = verify_audit_log(flair_dir)
    assert ok_log and count >= 5
    events = [e["event"] for e in read_audit_log(flair_dir)]
    assert "key.trust" in events
    assert "review.approved" in events
    assert "tag.create" in events
    assert "tag.move" in events

    # Reconciliation updates review and tag pointers without breaking chainHash binding
    old_h = c_data["commitHash"]
    new_h = "d" * 64
    apply_commit_hash_reconciliation({old_h: new_h}, branch_head=new_h, target_branch="main")
    tags = json.loads((flair_dir / "tags.json").read_text(encoding="utf-8"))
    assert tags["production"]["commitHash"] == new_h
    reviews = list((flair_dir / "reviews").glob("*.json"))
    assert any(json.loads(p.read_text(encoding="utf-8"))["commitHash"] == new_h for p in reviews)
