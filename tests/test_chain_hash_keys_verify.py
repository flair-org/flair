"""Tests for Step 1 (ADR 0014): chainHash, localSignature, flair keys, flair verify, and safe torch.load."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import pytest
import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.chain_hash import (
    sign_chain_hash,
    verify_commit_chain_hash,
    verify_commit_local_signature,
)
from flair_cli.cli.utils.commit_signing import LocalDiskSSHKey, SSHAgentIdentity, _compute_fingerprint_from_blob, _normalize_public_key_blob
from flair_cli.cli.utils.key_store import revoke_key, trust_public_key
from flair_cli.cli.utils.param_io import _load_pytorch_params
from flair_cli.main import app


def _make_ssh_identity(tmp_path: Path, name: str = "id_ed25519_test") -> tuple[SSHAgentIdentity, Path]:
    """Generate a real Ed25519 OpenSSH keypair in tmp_path."""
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
    identity = SSHAgentIdentity(
        agent_key=local_key,
        public_key_openssh=_normalize_public_key_blob(blob),
        fingerprint=_compute_fingerprint_from_blob(blob),
    )
    return identity, pub_path


def _init_local_repo(cli_runner, actor) -> Path:
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    res = cli_runner.invoke(app, ["init", "--name", "verify-test", "--framework", "PyTorch", "--skip-base-model"])
    assert res.exit_code == 0, res.output
    return actor["cwd"] / ".flair"


def _make_commit(cli_runner, cwd: Path, model_path: Path, message: str, weight_val: float) -> tuple[dict, Path]:
    state = {"linear.weight": torch.full((4, 4), weight_val), "linear.bias": torch.zeros(4)}
    torch.save(state, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
    res = cli_runner.invoke(app, ["commit", "-m", message])
    assert res.exit_code == 0, res.output

    head = json.loads((cwd / ".flair" / "HEAD").read_text(encoding="utf-8"))
    c_hash = head["latestCommitHash"]
    c_dir = cwd / ".flair" / ".local_commits" / c_hash
    c_data = json.loads((c_dir / "commit.json").read_text(encoding="utf-8"))
    return c_data, c_dir


class _UnsafePickle:
    def __reduce__(self):
        return (eval, ("1+1",))


def test_param_io_rejects_unsafe_pickle_with_weights_only(tmp_path: Path):
    safe_path = tmp_path / "safe.pt"
    torch.save({"w": torch.ones(2, 2)}, safe_path)
    loaded = _load_pytorch_params(safe_path)
    assert loaded is not None and "w" in loaded

    unsafe_path = tmp_path / "unsafe.pt"
    torch.save(_UnsafePickle(), unsafe_path)
    warnings: list[str] = []
    assert _load_pytorch_params(unsafe_path, warn=warnings.append) is None
    assert any("weights_only=True" in w for w in warnings)


def test_keys_trust_list_export_revoke_flow(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    flair_dir = _init_local_repo(cli_runner, actor)
    identity, pub_path = _make_ssh_identity(tmp_path)

    with patch("flair_cli.cli.keys.load_ssh_agent_identities", return_value=[identity]):
        exported_path = tmp_path / "exported.pub"
        res_exp = cli_runner.invoke(app, ["keys", "export", "--out", str(exported_path)])
        assert res_exp.exit_code == 0, res_exp.output
        assert exported_path.read_text(encoding="utf-8").strip().startswith("ssh-ed25519 ")

    res_trust = cli_runner.invoke(app, ["keys", "trust", str(pub_path), "--label", "Alice"])
    assert res_trust.exit_code == 0, res_trust.output
    assert identity.fingerprint in res_trust.output

    res_list = cli_runner.invoke(app, ["keys", "list"])
    assert res_list.exit_code == 0, res_list.output
    assert "TRUSTED" in res_list.output
    assert "Alice" in res_list.output

    res_rev = cli_runner.invoke(app, ["keys", "revoke", identity.fingerprint, "--reason", "rotation"])
    assert res_rev.exit_code == 0, res_rev.output
    assert "revoked" in res_rev.output.lower()

    # Re-trusting a revoked key must fail loudly.
    res_retrust = cli_runner.invoke(app, ["keys", "trust", str(pub_path)])
    assert res_retrust.exit_code == 1

    # Trust store must never contain private key material.
    trust_raw = (flair_dir / "keys" / "trust.json").read_text(encoding="utf-8")
    assert "PRIVATE KEY" not in trust_raw


def test_commit_policy_requires_signature_fails_without_key(cli_runner, multi_actor_env):
    actor = multi_actor_env["actor_a"]
    repo_dir = actor["cwd"]
    flair_dir = _init_local_repo(cli_runner, actor)
    (flair_dir / "policy.yaml").write_text("require_signature: true\n", encoding="utf-8")

    model_path = repo_dir / "model.pt"
    torch.save({"w": torch.ones(2, 2)}, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0

    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[]):
        res = cli_runner.invoke(app, ["commit", "-m", "should fail unsigned"])
    assert res.exit_code == 1
    assert "require_signature" in res.output


def test_verify_passes_signed_chain_and_survives_reconciliation(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    repo_dir = actor["cwd"]
    flair_dir = _init_local_repo(cli_runner, actor)
    identity, pub_path = _make_ssh_identity(tmp_path)
    trust_public_key(flair_dir, pub_path.read_text(encoding="utf-8"), label="Alice")

    model_path = repo_dir / "model.pt"
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[identity]):
        c1, d1 = _make_commit(cli_runner, repo_dir, model_path, "genesis", 1.0)
        c2, d2 = _make_commit(cli_runner, repo_dir, model_path, "step 2", 1.25)

    assert c1["chainHash"]
    assert c2["previousCommitChainHash"] == c1["chainHash"]

    res_ok = cli_runner.invoke(app, ["verify", "--all"])
    assert res_ok.exit_code == 0, res_ok.output
    assert "Verified 2 commit(s)" in res_ok.output

    # Simulate Commit Hash Reconciliation (UUID -> SHA-256 commitHash rewrite).
    new_c1, new_c2 = "a" * 64, "b" * 64
    c1["commitHash"] = new_c1
    c2["commitHash"] = new_c2
    c2["previousCommitHash"] = new_c1
    (d1 / "commit.json").write_text(json.dumps(c1, indent=2), encoding="utf-8")
    (d2 / "commit.json").write_text(json.dumps(c2, indent=2), encoding="utf-8")
    d1.rename(flair_dir / ".local_commits" / new_c1)
    d2.rename(flair_dir / ".local_commits" / new_c2)
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    head["latestCommitHash"] = new_c2
    head["previousCommit"] = new_c2
    (flair_dir / "HEAD").write_text(json.dumps(head, indent=2), encoding="utf-8")

    res_after_recon = cli_runner.invoke(app, ["verify"])
    assert res_after_recon.exit_code == 0, res_after_recon.output


def test_verify_detects_tamper_missing_chainhash_and_revocation(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    repo_dir = actor["cwd"]
    flair_dir = _init_local_repo(cli_runner, actor)
    identity, pub_path = _make_ssh_identity(tmp_path)
    trust_public_key(flair_dir, pub_path.read_text(encoding="utf-8"), label="Alice")

    model_path = repo_dir / "model.pt"
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[identity]):
        c1, d1 = _make_commit(cli_runner, repo_dir, model_path, "genesis", 1.0)

    # 1. Normal revocation after signing keeps earlier signature valid.
    revoke_key(flair_dir, identity.fingerprint, reason="rotated", compromised=False, revoked_at="2099-01-01T00:00:00Z")
    status, _ = verify_commit_local_signature(c1, flair_dir)
    assert status == "valid"

    # Signature stamped after revokedAt is rejected.
    c_later = dict(c1)
    c_later["localSignature"] = sign_chain_hash(c1["chainHash"], identity, signed_at="2099-02-01T00:00:00Z")
    status_later, reason_later = verify_commit_local_signature(c_later, flair_dir)
    assert status_later == "invalid"
    assert "revoked" in reason_later

    # 2. Compromised revocation flags even earlier historical signatures.
    revoke_key(flair_dir, identity.fingerprint, reason="leaked", compromised=True)
    res_comp = cli_runner.invoke(app, ["verify"])
    assert res_comp.exit_code == 1
    assert "compromised" in res_comp.output

    # Restore fresh trust store and test tamper detection.
    (flair_dir / "keys" / "trust.json").unlink()
    trust_public_key(flair_dir, pub_path.read_text(encoding="utf-8"), label="Alice")

    tampered = dict(c1)
    tampered["message"] = "silently altered"
    (d1 / "commit.json").write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    res_tamper = cli_runner.invoke(app, ["verify"])
    assert res_tamper.exit_code == 1
    assert "chainHash mismatch" in res_tamper.output

    # Missing chainHash must fail hard (no legacy fallback).
    no_chain = dict(c1)
    no_chain.pop("chainHash", None)
    (d1 / "commit.json").write_text(json.dumps(no_chain, indent=2), encoding="utf-8")
    ok, reason = verify_commit_chain_hash(no_chain)
    assert not ok
    assert "missing required field 'chainHash'" in reason
    res_no_chain = cli_runner.invoke(app, ["verify"])
    assert res_no_chain.exit_code == 1
