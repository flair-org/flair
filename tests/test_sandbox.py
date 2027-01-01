"""Tests for ADR 0015: lightweight zero-Docker evaluator sandbox (bwrap, sandbox-exec, Windows Job Object)."""
from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import torch
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from flair_cli.cli.utils.commit_signing import (
    LocalDiskSSHKey,
    SSHAgentIdentity,
    _compute_fingerprint_from_blob,
    _normalize_public_key_blob,
)
from flair_cli.cli.utils.eval_store import _RUNNER_BOOTSTRAP
from flair_cli.cli.utils.governance_store import check_push_policy
from flair_cli.cli.utils.key_store import trust_public_key
from flair_cli.cli.utils.sandbox import (
    MAX_CAPTURE_BYTES,
    SandboxUnavailableError,
    build_bwrap_command,
    build_seatbelt_profile,
    resolve_sandbox_plan,
    run_python_in_sandbox,
    to_wsl_path,
)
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


def test_resolve_sandbox_plan_cross_platform_fail_closed():
    # Linux with bwrap -> strict
    p_linux = resolve_sandbox_plan("auto", os_name="linux", which_fn=lambda n: "/usr/bin/bwrap" if n == "bwrap" else None)
    assert p_linux.backend == "bwrap" and p_linux.isolation_level == "strict" and p_linux.network_blocked

    # Linux without bwrap -> fail closed
    with pytest.raises(SandboxUnavailableError, match="bubblewrap"):
        resolve_sandbox_plan("auto", os_name="linux", which_fn=lambda n: None)

    # Linux without bwrap + --allow-unsandboxed -> none
    p_linux_fb = resolve_sandbox_plan("auto", allow_unsandboxed=True, os_name="linux", which_fn=lambda n: None)
    assert p_linux_fb.backend == "none" and p_linux_fb.isolation_level == "none"

    # macOS with sandbox-exec -> strict
    p_mac = resolve_sandbox_plan("auto", os_name="darwin", which_fn=lambda n: "/usr/bin/sandbox-exec" if n == "sandbox-exec" else None)
    assert p_mac.backend == "sandbox-exec" and p_mac.isolation_level == "strict" and p_mac.network_blocked

    # Windows auto -> fail closed without --allow-unsandboxed
    with pytest.raises(SandboxUnavailableError, match="Windows"):
        resolve_sandbox_plan("auto", os_name="win32")

    # Windows auto + --allow-unsandboxed -> job (partial, honestly NOT strict)
    p_win = resolve_sandbox_plan("auto", allow_unsandboxed=True, os_name="win32")
    assert p_win.backend == "job" and p_win.isolation_level == "partial" and not p_win.network_blocked

    # Explicit --sandbox wsl-bwrap when probed available -> strict
    p_wsl = resolve_sandbox_plan("wsl-bwrap", os_name="win32", wsl_bwrap_available=True)
    assert p_wsl.backend == "wsl-bwrap" and p_wsl.isolation_level == "strict" and p_wsl.network_blocked

    # Explicit --sandbox none without --allow-unsandboxed -> fail closed
    with pytest.raises(SandboxUnavailableError):
        resolve_sandbox_plan("none", allow_unsandboxed=False)


def test_build_bwrap_command_enforces_network_ro_and_no_secrets(tmp_path: Path):
    script = tmp_path / "eval.py"
    model = tmp_path / "model.pt"
    dataset = tmp_path / "ds"
    scratch = tmp_path / "scratch"
    script.write_text("def evaluate(m, d, s): return {'a': 1.0}\n", encoding="utf-8")
    model.write_bytes(b"weights")
    dataset.mkdir()
    scratch.mkdir()

    cmd = build_bwrap_command(
        bwrap_bin="/usr/bin/bwrap",
        python_exe="/opt/venv/bin/python",
        bootstrap_code="pass",
        script_path=script,
        model_path=model,
        dataset_path=dataset,
        seed=7,
        scratch_dir=scratch,
        python_ro_roots=["/opt/venv"],
        system_ro_dirs=["/usr", "/bin", "/lib"],
        max_memory_mb=2048,
        max_cpu_seconds=60,
    )

    assert "--unshare-net" in cmd
    assert "--unshare-all" in cmd
    assert "--clearenv" in cmd
    assert "--die-with-parent" in cmd
    assert "--new-session" in cmd
    # Inputs mounted read-only, never writable.
    for target in ("/sandbox/evaluator.py", "/sandbox/model.pt", "/sandbox/dataset"):
        idx = cmd.index(target)
        assert cmd[idx - 2] == "--ro-bind"
    venv_idx = cmd.index("/opt/venv")
    assert cmd[venv_idx - 1] == "--ro-bind" and cmd[venv_idx + 1] == "/opt/venv"
    # Home/SSH/Flair dirs never mounted.
    joined = " ".join(cmd)
    assert ".ssh" not in joined
    assert ".flair" not in joined
    assert "2048" in cmd and "60" in cmd


def test_build_seatbelt_profile_blocks_network_and_limits_writes(tmp_path: Path):
    script = tmp_path / "eval.py"
    model = tmp_path / "model.pt"
    dataset = tmp_path / "ds"
    scratch = tmp_path / "scratch"
    script.write_text("pass", encoding="utf-8")
    model.write_bytes(b"w")
    dataset.mkdir()
    scratch.mkdir()

    profile = build_seatbelt_profile(
        script_path=script,
        model_path=model,
        dataset_path=dataset,
        scratch_dir=scratch,
        python_ro_roots=["/opt/venv"],
    )
    assert "(deny default)" in profile
    assert "(deny network*)" in profile
    assert "(allow file-read* file-write*" in profile
    assert ".ssh" not in profile
    assert ".flair" not in profile


def test_to_wsl_path():
    assert to_wsl_path(Path(r"C:\Users\dev\model.pt")).startswith("/mnt/c/") or to_wsl_path(Path("/tmp/a")) == "/tmp/a"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows Job Object live test")
def test_windows_job_object_runs_times_out_and_caps_output(tmp_path: Path):
    plan = resolve_sandbox_plan("job", allow_unsandboxed=True, os_name="win32")
    model = tmp_path / "m.pt"
    ds = tmp_path / "ds"
    model.write_bytes(b"")
    ds.mkdir()

    # 1. Normal execution returns valid metrics
    ok_script = tmp_path / "ok.py"
    ok_script.write_text("def evaluate(m, d, s): return {'acc': 0.91}\n", encoding="utf-8")
    rc, out, _, _ = run_python_in_sandbox(
        plan=plan,
        bootstrap_code=_RUNNER_BOOTSTRAP,
        script_path=ok_script,
        model_path=model,
        dataset_path=ds,
        seed=42,
        timeout=30,
    )
    assert rc == 0
    assert "__FLAIR_EVAL_RESULT__" in out

    # 2. Runaway script killed by timeout
    hang_script = tmp_path / "hang.py"
    hang_script.write_text("import time\ndef evaluate(m, d, s): time.sleep(30)\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="timed out"):
        run_python_in_sandbox(
            plan=plan,
            bootstrap_code=_RUNNER_BOOTSTRAP,
            script_path=hang_script,
            model_path=model,
            dataset_path=ds,
            seed=42,
            timeout=1.0,
        )

    # 3. Output flood is capped at MAX_CAPTURE_BYTES
    spam_script = tmp_path / "spam.py"
    spam_script.write_text("def evaluate(m, d, s):\n    print('x' * 2_000_000)\n    return {'acc': 1.0}\n", encoding="utf-8")
    _, out_spam, _, _ = run_python_in_sandbox(
        plan=plan,
        bootstrap_code=_RUNNER_BOOTSTRAP,
        script_path=spam_script,
        model_path=model,
        dataset_path=ds,
        seed=42,
        timeout=30,
    )
    assert len(out_spam.encode("utf-8")) <= MAX_CAPTURE_BYTES


def test_eval_cli_fails_closed_and_policy_audit_reflect_isolation(cli_runner, multi_actor_env, tmp_path: Path):
    actor = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor["config"])
    os.chdir(actor["cwd"])
    alice, alice_pub = _make_ssh_identity(tmp_path)

    assert cli_runner.invoke(app, ["init", "--name", "sb-repo", "--framework", "PyTorch", "--skip-base-model"]).exit_code == 0
    flair_dir = actor["cwd"] / ".flair"
    trust_public_key(flair_dir, alice_pub.read_text(encoding="utf-8"), label="Alice")

    model_path = actor["cwd"] / "model.pt"
    torch.save({"w": torch.ones(2, 2)}, model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", str(model_path), "--classes", "a,b"]).exit_code == 0
    with patch("flair_cli.cli.utils.chain_hash.load_ssh_agent_identities", return_value=[alice]):
        assert cli_runner.invoke(app, ["commit", "-m", "c1"]).exit_code == 0

    head_h = json.loads((flair_dir / "HEAD").read_text(encoding="utf-8"))["latestCommitHash"]
    c_data = json.loads((flair_dir / ".local_commits" / head_h / "commit.json").read_text(encoding="utf-8"))

    ds = tmp_path / "ds"
    ds.mkdir()
    (ds / "d.csv").write_bytes(b"1,2\n")
    script = tmp_path / "e.py"
    script.write_text("def evaluate(m, d, s): return {'accuracy': 0.9}\n", encoding="utf-8")
    assert cli_runner.invoke(
        app,
        ["eval", "register", "--name", "e1", "--script", str(script), "--dataset", str(ds), "--metric", "accuracy:higher"],
    ).exit_code == 0

    if sys.platform == "win32" or not shutil.which("bwrap"):
        # Fail closed without --allow-unsandboxed
        res_block = cli_runner.invoke(app, ["eval", "run", "--commit", "HEAD", "--eval", "e1", "--dataset", str(ds)])
        assert res_block.exit_code == 2
        assert "allow-unsandboxed" in res_block.output

        # Allowed run records partial (Windows) or none
        with patch("flair_cli.cli.utils.eval_store.load_ssh_agent_identities", return_value=[alice]):
            res_ok = cli_runner.invoke(
                app,
                ["eval", "run", "--commit", "HEAD", "--eval", "e1", "--dataset", str(ds), "--allow-unsandboxed"],
            )
        assert res_ok.exit_code == 0, res_ok.output

        # Audit warns on non-strict eval by default
        pack_warn = tmp_path / "pack_warn"
        res_warn = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(pack_warn)])
        assert res_warn.exit_code == 2
        assert "isolationLevel" in (pack_warn / "limitations.md").read_text(encoding="utf-8")

        # require_sandbox: true makes both push policy and audit fail
        (flair_dir / "policy.yaml").write_text("require_sandbox: true\n", encoding="utf-8")
        ok_push, reason_push = check_push_policy(flair_dir, [(c_data, flair_dir / ".local_commits" / head_h)], "main")
        assert not ok_push and "strict sandbox" in reason_push
        res_fail = cli_runner.invoke(app, ["audit", "HEAD", "--output", str(tmp_path / "pack_fail")])
        assert res_fail.exit_code == 1


@pytest.mark.skipif(
    not (sys.platform.startswith("linux") and shutil.which("bwrap")),
    reason="Requires Linux with bubblewrap ('bwrap') installed",
)
def test_real_bwrap_blocks_network_and_readonly_writes(tmp_path: Path):
    plan = resolve_sandbox_plan("bwrap", os_name="linux")
    model = tmp_path / "m.pt"
    ds = tmp_path / "ds"
    model.write_bytes(b"weights")
    ds.mkdir()
    (ds / "data.txt").write_text("ok", encoding="utf-8")

    # Network connection must fail inside bwrap --unshare-net
    net_script = tmp_path / "net.py"
    net_script.write_text(
        "import socket\n"
        "def evaluate(m, d, s):\n"
        "    try:\n"
        "        socket.create_connection(('1.1.1.1', 80), timeout=1)\n"
        "        return {'blocked': 0.0}\n"
        "    except OSError:\n"
        "        return {'blocked': 1.0}\n",
        encoding="utf-8",
    )
    rc, out, err, _ = run_python_in_sandbox(
        plan=plan,
        bootstrap_code=_RUNNER_BOOTSTRAP,
        script_path=net_script,
        model_path=model,
        dataset_path=ds,
        seed=1,
        timeout=30,
    )
    assert rc == 0, err
    assert '"blocked": 1.0' in out

    # Writing to read-only dataset path must fail
    ro_script = tmp_path / "ro.py"
    ro_script.write_text(
        "import pathlib\n"
        "def evaluate(m, d, s):\n"
        "    try:\n"
        "        (pathlib.Path(d) / 'pwned').write_text('x')\n"
        "        return {'ro': 0.0}\n"
        "    except OSError:\n"
        "        return {'ro': 1.0}\n",
        encoding="utf-8",
    )
    rc_ro, out_ro, err_ro, _ = run_python_in_sandbox(
        plan=plan,
        bootstrap_code=_RUNNER_BOOTSTRAP,
        script_path=ro_script,
        model_path=model,
        dataset_path=ds,
        seed=1,
        timeout=30,
    )
    assert rc_ro == 0, err_ro
    assert '"ro": 1.0' in out_ro
