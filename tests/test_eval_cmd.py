"""Tests for Step 2 (ADR 0014): flair eval register, run, verify, list, show."""
from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import patch

import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.commit_reconciliation import apply_commit_hash_reconciliation
from flair_cli.cli.utils.commit_signing import (
    LocalDiskSSHKey,
    SSHAgentIdentity,
    _compute_fingerprint_from_blob,
    _normalize_public_key_blob,
)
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


def _init_repo_with_commit(cli_runner, actor, identity: SSHAgentIdentity, weight_val: float = 1.0) -> tuple[Path, dict]:
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    assert cli_runner.invoke(app, ["init", "--name", "eval-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0

    model_path = actor["cwd"] / "model.pt"
    torch.save({"w": torch.full((2, 2), weight_val)}, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[identity]):
        res = cli_runner.invoke(app, ["commit", "-m", "initial commit"])
    assert res.exit_code == 0, res.output

    flair_dir = actor["cwd"] / ".flair"
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    c_data = json.loads((flair_dir / ".local_commits" / head["latestCommitHash"] / "commit.json").read_text(encoding="utf-8"))
    return flair_dir, c_data


def _write_dataset(dataset_dir: Path, content: bytes = b"x,y\n1,1\n2,0\n") -> Path:
    dataset_dir.mkdir(parents=True, exist_ok=True)
    (dataset_dir / "data.csv").write_bytes(content)
    return dataset_dir


def _write_deterministic_eval(path: Path) -> Path:
    path.write_text(
        "import torch\n"
        "def evaluate(model_path, dataset_path, seed):\n"
        "    sd = torch.load(model_path, map_location='cpu', weights_only=True)\n"
        "    mean_val = float(sd['w'].mean().item())\n"
        "    return {'accuracy': round(0.8 + 0.1 * mean_val, 6), 'val_loss': round(0.5 / max(mean_val, 0.1), 6)}\n",
        encoding="utf-8",
    )
    return path


def test_eval_register_refuses_overwrite_and_detects_dataset_tamper(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    flair_dir, _ = _init_repo_with_commit(cli_runner, actor, alice, weight_val=1.0)
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")

    ds = _write_dataset(tmp_path / "holdout")
    script = _write_deterministic_eval(tmp_path / "eval_det.py")

    res_reg = cli_runner.invoke(
        app,
        ["eval", "register", "--name", "holdout-v1", "--script", str(script), "--dataset", str(ds),
         "--metric", "accuracy:higher", "--metric", "val_loss:lower", "--seed", "42"],
    )
    assert res_reg.exit_code == 0, res_reg.output

    # Refuses overwrite
    res_dup = cli_runner.invoke(
        app,
        ["eval", "register", "--name", "holdout-v1", "--script", str(script), "--dataset", str(ds),
         "--metric", "accuracy:higher"],
    )
    assert res_dup.exit_code == 1

    # Change 1 byte of dataset -> exit code 3
    (ds / "data.csv").write_bytes(b"x,y\n1,1\n2,1\n")
    res_mismatch = cli_runner.invoke(app, ["eval", "run", "--commit", "HEAD", "--eval", "holdout-v1", "--dataset", str(ds)])
    assert res_mismatch.exit_code == 3

    # --allow-dataset-mismatch records unverified-dataset
    with patch("flair_cli.cli.utils.eval_store.load_ssh_agent_identities", return_value=[alice]):
        res_allow = cli_runner.invoke(
            app,
            ["eval", "run", "--commit", "HEAD", "--eval", "holdout-v1", "--dataset", str(ds),
             "--allow-dataset-mismatch", "--allow-unsandboxed"],
        )
    assert res_allow.exit_code == 0, res_allow.output
    results = list((flair_dir / "evals" / "results").glob("*.json"))
    assert len(results) == 1
    assert json.loads(results[0].read_text(encoding="utf-8"))["datasetStatus"] == "unverified-dataset"


def test_eval_script_tamper_and_nondeterminism_and_gates_and_crash(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    flair_dir, _ = _init_repo_with_commit(cli_runner, actor, alice, weight_val=1.0)
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")
    ds = _write_dataset(tmp_path / "holdout")

    # 1. Nondeterministic evaluator fails --repeat 3 with exit code 4
    nd_script = tmp_path / "eval_nd.py"
    nd_script.write_text(
        "import time\n"
        "def evaluate(model_path, dataset_path, seed):\n"
        "    return {'accuracy': (time.time_ns() % 1000) / 1000.0}\n",
        encoding="utf-8",
    )
    assert cli_runner.invoke(
        app,
        ["eval", "register", "--name", "nd-v1", "--script", str(nd_script), "--dataset", str(ds),
         "--metric", "accuracy:higher"],
    ).exit_code == 0
    res_nd = cli_runner.invoke(
        app,
        ["eval", "run", "--commit", "HEAD", "--eval", "nd-v1", "--dataset", str(ds), "--repeat", "3", "--allow-unsandboxed"],
    )
    assert res_nd.exit_code == 4

    # 2. Crashing evaluator fails with exit code 2
    crash_script = tmp_path / "eval_crash.py"
    crash_script.write_text("def evaluate(m, d, s): raise RuntimeError('boom')\n", encoding="utf-8")
    assert cli_runner.invoke(
        app,
        ["eval", "register", "--name", "crash-v1", "--script", str(crash_script), "--dataset", str(ds),
         "--metric", "accuracy:higher"],
    ).exit_code == 0
    res_crash = cli_runner.invoke(app, ["eval", "run", "--commit", "HEAD", "--eval", "crash-v1", "--dataset", str(ds), "--allow-unsandboxed"])
    assert res_crash.exit_code == 2

    # 3. Deterministic evaluator: gate fail -> exit 1; script tamper -> exit 2
    det_script = _write_deterministic_eval(tmp_path / "eval_det.py")
    assert cli_runner.invoke(
        app,
        ["eval", "register", "--name", "det-v1", "--script", str(det_script), "--dataset", str(ds),
         "--metric", "accuracy:higher"],
    ).exit_code == 0

    with patch("flair_cli.cli.utils.eval_store.load_ssh_agent_identities", return_value=[alice]):
        res_gate_fail = cli_runner.invoke(
            app,
            ["eval", "run", "--commit", "HEAD", "--eval", "det-v1", "--dataset", str(ds), "--min", "accuracy=0.99", "--allow-unsandboxed"],
        )
    assert res_gate_fail.exit_code == 1

    # Tamper stored copy of script -> hash check fails with exit code 2
    stored_script = flair_dir / "evals" / "scripts" / "det-v1.py"
    stored_script.write_text(stored_script.read_text(encoding="utf-8") + "\n# tampered\n", encoding="utf-8")
    res_tampered = cli_runner.invoke(app, ["eval", "run", "--commit", "HEAD", "--eval", "det-v1", "--dataset", str(ds), "--allow-unsandboxed"])
    assert res_tampered.exit_code == 2
    assert "SHA-256 mismatch" in res_tampered.output


def test_eval_independent_rerun_list_show_and_reconciliation(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    alice, alice_pub = _make_ssh_identity(tmp_path, "alice")
    bob, bob_pub = _make_ssh_identity(tmp_path, "bob")

    flair_dir, c_data = _init_repo_with_commit(cli_runner, actor, alice, weight_val=1.0)
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")
    trust_public_key(flair_dir, bob_pub.read_text(encoding="utf-8"), label="Bob")

    ds = _write_dataset(tmp_path / "holdout")
    script = _write_deterministic_eval(tmp_path / "eval_det.py")
    assert cli_runner.invoke(
        app,
        ["eval", "register", "--name", "holdout-v1", "--script", str(script), "--dataset", str(ds),
         "--metric", "accuracy:higher", "--metric", "val_loss:lower"],
    ).exit_code == 0

    # Alice runs eval on her own commit -> evaluated-local
    with patch("flair_cli.cli.utils.eval_store.load_ssh_agent_identities", return_value=[alice]):
        res_run = cli_runner.invoke(
            app,
            ["eval", "run", "--commit", "HEAD", "--eval", "holdout-v1", "--dataset", str(ds),
             "--repeat", "2", "--min", "accuracy=0.85", "--allow-unsandboxed"],
        )
    assert res_run.exit_code == 0, res_run.output
    assert "evaluated-local" in res_run.output

    # Bob re-runs eval -> upgraded to evaluated-independent
    with patch("flair_cli.cli.utils.eval_store.load_ssh_agent_identities", return_value=[bob]):
        res_verify = cli_runner.invoke(
            app,
            ["eval", "verify", "HEAD", "--rerun", "--dataset", str(ds), "--allow-unsandboxed"],
        )
    assert res_verify.exit_code == 0, res_verify.output
    assert "evaluated-independent" in res_verify.output

    # List & show work
    res_list = cli_runner.invoke(app, ["eval", "list", "--commit", "HEAD"])
    assert res_list.exit_code == 0, res_list.output
    assert "evaluated-independent" in res_list.output

    results = sorted((flair_dir / "evals" / "results").glob("*.json"))
    assert len(results) == 2
    indep_rec = next(json.loads(p.read_text(encoding="utf-8")) for p in results if json.loads(p.read_text(encoding="utf-8"))["trustTier"] == "evaluated-independent")
    res_show = cli_runner.invoke(app, ["eval", "show", indep_rec["resultId"]])
    assert res_show.exit_code == 0, res_show.output
    assert '"trustTier": "evaluated-independent"' in res_show.output

    # Simulate Commit Hash Reconciliation (UUID -> SHA-256)
    old_hash = c_data["commitHash"]
    new_hash = "c" * 64
    apply_commit_hash_reconciliation({old_hash: new_hash}, branch_head=new_hash, target_branch="main")
    head = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))
    head["latestCommitHash"] = new_hash
    (flair_dir / "HEAD").write_text(json.dumps(head, indent=2), encoding="utf-8")

    # Sidecar pointer was updated AND static verification still passes without re-signing!
    reconciled_rec = json.loads((flair_dir / "evals" / "results" / f"{indep_rec['resultId']}.json").read_text(encoding="utf-8"))
    assert reconciled_rec["commitHash"] == new_hash
    res_static = cli_runner.invoke(app, ["eval", "verify", new_hash, "--result-id", indep_rec["resultId"]])
    assert res_static.exit_code == 0, res_static.output
    assert "evaluated-independent" in res_static.output
