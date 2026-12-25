"""Tests for Step 3 (ADR 0014): flair audit pack, log, diff, and local inventory."""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path
from unittest.mock import patch

import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.audit_log import append_audit_event, verify_audit_log
from flair_cli.cli.utils.commit_signing import (
    LocalDiskSSHKey,
    SSHAgentIdentity,
    _compute_fingerprint_from_blob,
    _normalize_public_key_blob,
)
from flair_cli.cli.utils.key_store import revoke_key, trust_public_key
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


def _setup_two_commit_repo(cli_runner, actor, identity: SSHAgentIdentity) -> tuple[Path, dict, dict]:
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    assert cli_runner.invoke(app, ["init", "--name", "audit-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0

    model_path = actor["cwd"] / "model.pt"
    base_w = torch.linspace(-1.0, 1.0, 1024).reshape(32, 32)
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[identity]):
        torch.save({"w": base_w}, model_path)
        assert cli_runner.invoke(app, ["add"]).exit_code == 0
        assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
        assert cli_runner.invoke(app, ["commit", "-m", "genesis commit"]).exit_code == 0
        flair_dir = actor["cwd"] / ".flair"
        h1 = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]
        c1 = json.loads((flair_dir / ".local_commits" / h1 / "commit.json").read_text(encoding="utf-8"))

        updated_w = base_w.clone()
        updated_w[0, 0] += 0.01
        torch.save({"w": updated_w}, model_path)
        assert cli_runner.invoke(app, ["add"]).exit_code == 0
        assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
        assert cli_runner.invoke(app, ["commit", "-m", "second commit"]).exit_code == 0
        h2 = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]
        c2 = json.loads((flair_dir / ".local_commits" / h2 / "commit.json").read_text(encoding="utf-8"))

    return flair_dir, c1, c2


def test_audit_pack_determinism_redact_and_warnings(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    flair_dir, _, c2 = _setup_two_commit_repo(cli_runner, actor, alice)
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")

    # No eval records -> exit code 2 (PASS with warnings)
    pack_a = tmp_path / "pack_a"
    with patch("flair_cli.cli.utils.audit_pack.load_ssh_agent_identities", return_value=[alice]):
        res_a = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(pack_a), "--format", "json,html"])
    assert res_a.exit_code == 2, res_a.output
    for fname in ("lineage.json", "provenance.json", "evals.json", "reviews.json", "changes.json", "summary.html", "limitations.md", "manifest.json", "manifest.sig"):
        assert (pack_a / fname).exists(), f"Missing {fname}"

    # Second clone produces byte-identical manifest.json hashes!
    clone_dir = tmp_path / "clone_b"
    shutil.copytree(actor["cwd"], clone_dir)
    os.chdir(clone_dir)
    pack_b = tmp_path / "pack_b"
    with patch("flair_cli.cli.utils.audit_pack.load_ssh_agent_identities", return_value=[alice]):
        res_b = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(pack_b), "--format", "json,html", "--framework", "eu-ai-act"])
    assert res_b.exit_code == 2
    manifest_a = json.loads((pack_a / "manifest.json").read_text(encoding="utf-8"))
    manifest_b = json.loads((pack_b / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_a["files"]["lineage.json"] == manifest_b["files"]["lineage.json"]
    assert manifest_a["files"]["provenance.json"] == manifest_b["files"]["provenance.json"]
    assert manifest_a["files"]["limitations.md"] == manifest_b["files"]["limitations.md"]
    assert "EU" in (pack_b / "summary.html").read_text(encoding="utf-8") or "Record-Keeping" in (pack_b / "summary.html").read_text(encoding="utf-8")

    # --redact strips commit messages while preserving hashes & noting limits
    pack_red = tmp_path / "pack_red"
    res_red = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(pack_red), "--redact"])
    assert res_red.exit_code == 2
    lineage_red = json.loads((pack_red / "lineage.json").read_text(encoding="utf-8"))
    assert all(c["message"] == "[REDACTED]" for c in lineage_red["commits"])
    assert lineage_red["commits"][-1]["chainHash"] == c2["chainHash"]
    assert "Redaction notice" in (pack_red / "limitations.md").read_text(encoding="utf-8")


def test_audit_detects_tamper_revocation_and_missing_delta(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    flair_dir, c1, c2 = _setup_two_commit_repo(cli_runner, actor, alice)
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")

    # 1. Tamper historical commit -> exit 1 and names first bad commit
    c1_file = flair_dir / ".local_commits" / c1["commitHash"] / "commit.json"
    tampered = dict(c1, message="tampered history")
    c1_file.write_text(json.dumps(tampered, indent=2), encoding="utf-8")
    res_tamper = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(tmp_path / "p_tamper")])
    assert res_tamper.exit_code == 1
    assert c1["commitHash"][:12] in res_tamper.output

    # Restore c1 and test compromised key -> exit 1
    c1_file.write_text(json.dumps(c1, indent=2), encoding="utf-8")
    revoke_key(flair_dir, alice.fingerprint, reason="compromised", compromised=True)
    res_rev = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(tmp_path / "p_rev")])
    assert res_rev.exit_code == 1
    assert "compromised" in res_rev.output

    # Restore trust store and delete delta artifact -> exit 1
    (flair_dir / "keys" / "trust.json").unlink()
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")
    assert c2["commitType"] == "DELTA"
    delta_dir = flair_dir / ".local_commits" / c2["commitHash"] / ".delta_params"
    shutil.rmtree(delta_dir)
    res_miss = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(tmp_path / "p_miss")])
    assert res_miss.exit_code == 1


def test_audit_log_diff_and_inventory(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    flair_dir, c1, c2 = _setup_two_commit_repo(cli_runner, actor, alice)
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")

    # Hash-chained audit log
    append_audit_event(flair_dir, "key.trust", actor="alice", details={"fingerprint": alice.fingerprint})
    append_audit_event(flair_dir, "tag.create", actor="alice", details={"name": "v1"})
    ok, _, count = verify_audit_log(flair_dir)
    assert ok and count == 2

    res_log = cli_runner.invoke(app, ["audit", "log"])
    assert res_log.exit_code == 0, res_log.output
    assert "key.trust" in res_log.output

    # Tamper audit log line -> exit 1
    log_path = flair_dir / "audit" / "log"
    lines = log_path.read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace("key.trust", "key.forged")
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res_bad_log = cli_runner.invoke(app, ["audit", "log"])
    assert res_bad_log.exit_code == 1

    # Audit diff between two commits
    res_diff = cli_runner.invoke(app, ["audit", "diff", c1["commitHash"], c2["commitHash"], "--json"])
    assert res_diff.exit_code == 0, res_diff.output
    diff_data = json.loads(res_diff.output)
    assert diff_data["commitsBetween"] == [c2["commitHash"]]

    # Local inventory scan
    res_inv = cli_runner.invoke(app, ["audit", "inventory", "--root", str(actor["cwd"].parent), "--json"])
    assert res_inv.exit_code == 0, res_inv.output
    inv_data = json.loads(res_inv.output)
    assert any(r["name"] == "audit-repo" for r in inv_data["repositories"])
