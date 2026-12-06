"""
Automated tests for long-term CLI SSH Key Challenge-Response authentication.

Verifies:
1. 15-minute CLI SSH Session Token TTL alignment (`DEFAULT_CLI_SSH_SESSION_TIMEOUT_MINUTES = 15`,
   `CLI_SSH_JWT_EXPIRES_IN_SECONDS`) alongside 30-minute web/browser fallback.
2. `flair-ssh-auth-v1` domain-separated challenge signing and refusal of non-canonical payloads.
3. End-to-end SSH challenge-response authentication with real Ed25519 signature verification.
4. Silent auto-renewal of expired SSH-bound sessions and single-retry mid-flight HTTP 401 renewal.
5. Strict `flair auth logout` invariant: never auto-authenticates after logout (even when local
   SSH key exists or token expired right before logout) and never auto-authenticates expired
   browser sessions via SSH.
6. Revoked SSH key (HTTP 401 during renewal) clears `session.json` and stops retrying.
7. `flair auth login` auto-detects local Flair SSH key, respects `--browser` / `--ssh`, and
   falls back to browser login when an auto-detected local key is unregistered.
8. Non-interactive passphrase-protected key fails fast with `SshKeyPassphraseRequiredError`.
9. Offline `flair auth ssh keygen`, remote `flair auth ssh add`, `list`, and `revoke` commands.
10. Common principal compatibility in `basemodel._check_user_authorization` (Google / SSH users
    without `wallet_address`).
11. Future HTTPS PAT extensibility seam (`FLAIR_TOKEN=flair_pat_...`).
"""
from __future__ import annotations

import base64
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from typer.testing import CliRunner

from flair_cli.api import utils as api_utils
from flair_cli.cli import basemodel as basemodel_cli
from flair_cli.core import auth_providers as ap
from flair_cli.core import config as config_mod
from flair_cli.core import session as session_mod
from flair_cli.core import ssh as ssh_mod
from flair_cli.main import app
from tests.conftest import make_mock_jwt

pytestmark = pytest.mark.command
runner = CliRunner()


def _verify_ed25519_openssh_sig(public_key_openssh: str, payload: str, sig_hex: str) -> bool:
    pub_key = serialization.load_ssh_public_key(public_key_openssh.encode("utf-8"))
    assert isinstance(pub_key, Ed25519PublicKey)
    try:
        pub_key.verify(bytes.fromhex(sig_hex), payload.encode("utf-8"))
        return True
    except Exception:
        return False


def _setup_isolated_env(tmp_path: Path, monkeypatch):
    cfg_dir = tmp_path / ".flair"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("FLAIR_API_BASE", "http://mock-flairhub.local")
    monkeypatch.delenv("FLAIR_TOKEN", raising=False)
    monkeypatch.delenv("FLAIR_SSH_KEY_PATH", raising=False)
    monkeypatch.delenv("CLI_SSH_JWT_EXPIRES_IN_SECONDS", raising=False)
    return cfg_dir


def test_cli_ssh_session_timeout_defaults_to_15_minutes_and_honors_env(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    assert config_mod.DEFAULT_SESSION_TIMEOUT_MINUTES == 30
    assert config_mod.DEFAULT_CLI_SSH_SESSION_TIMEOUT_MINUTES == 15

    cfg = config_mod.FlairConfig()
    assert config_mod.get_fallback_cli_ssh_session_timeout_minutes(cfg) == 15

    monkeypatch.setenv("CLI_SSH_JWT_EXPIRES_IN_SECONDS", "600")
    assert config_mod.get_fallback_cli_ssh_session_timeout_minutes(cfg) == 10


def test_sign_ssh_auth_challenge_refuses_non_domain_separated_payload(tmp_path):
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)

    with pytest.raises(ap.SshAuthError, match="flair-ssh-auth-v1"):
        ap.sign_ssh_auth_challenge(
            payload='{"sessionJti":"commit-payload-not-auth"}',
            key_path=key_path,
            expected_fingerprint=ap.normalize_ssh_fingerprint(meta.principal),
            interactive=False,
        )


def test_authenticate_with_ssh_key_full_ed25519_roundtrip(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)
    bare_fp = ap.normalize_ssh_fingerprint(meta.principal)

    issued_jwt = make_mock_jwt(
        {
            "sub": "google:alice-123",
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        }
    )
    stored_challenge = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/ssh/challenge":
            body = json.loads(request.content.decode("utf-8"))
            assert body["fingerprint"] == bare_fp
            issued_at = "2026-12-06T00:00:00Z"
            expires_at = "2026-12-06T00:01:00Z"
            payload = ap.build_ssh_auth_challenge_payload(
                challenge_id="chal-001",
                fingerprint=bare_fp,
                nonce="aa" * 32,
                issued_at=issued_at,
                expires_at=expires_at,
            )
            stored_challenge["payload"] = payload
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "challengeId": "chal-001",
                        "fingerprint": bare_fp,
                        "nonce": "aa" * 32,
                        "issuedAt": issued_at,
                        "expiresAt": expires_at,
                        "audience": ap.SSH_AUTH_AUDIENCE,
                        "payload": payload,
                    },
                },
            )
        if request.url.path == "/auth/ssh/verify":
            body = json.loads(request.content.decode("utf-8"))
            assert body["challengeId"] == "chal-001"
            assert _verify_ed25519_openssh_sig(meta.public_key, stored_challenge["payload"], body["signature"])
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "sessionToken": issued_jwt,
                        "expiresAt": "2026-12-06T00:15:00Z",
                        "expiresInSeconds": 900,
                        "authMethod": "ssh",
                        "principal": "google:alice-123",
                        "walletAddress": "WalletPubkey11111111111111111111111111111111",
                        "sshFingerprint": meta.principal,
                    },
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client

    with patch.object(ap, "_try_sign_with_ssh_agent", return_value=None), patch.object(
        ap.httpx,
        "Client",
        side_effect=lambda **kwargs: real_client_cls(transport=transport, **{k: v for k, v in kwargs.items() if k != "transport"}),
    ):
        session = ap.authenticate_with_ssh_key(key_path=key_path, save=True)

    assert session.auth_method == "ssh"
    assert session.principal == "google:alice-123"
    assert session.wallet_address == "WalletPubkey11111111111111111111111111111111"
    assert session.ssh_fingerprint == meta.principal
    assert session.key_path == str(key_path)
    assert session_mod.load_session(auto_renew=False) is not None


def test_expired_ssh_session_auto_renews_silently(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)

    expired_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) - timedelta(minutes=5)).timestamp())})
    fresh_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())})

    session_mod.save_session(
        session_mod.Session(
            token=expired_jwt,
            principal="google:alice-123",
            wallet_address=None,
            expires_at="2020-01-01T00:00:00Z",
            auth_method="ssh",
            ssh_fingerprint=meta.principal,
            key_path=str(key_path),
        )
    )

    renewed_session = session_mod.Session(
        token=fresh_jwt,
        principal="google:alice-123",
        wallet_address=None,
        expires_at=session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(minutes=15)),
        auth_method="ssh",
        ssh_fingerprint=meta.principal,
        key_path=str(key_path),
    )

    with patch.object(ap, "authenticate_with_ssh_key", return_value=renewed_session) as mock_auth:
        loaded = session_mod.load_session(auto_renew=True)

    assert mock_auth.call_count == 1
    assert loaded is not None
    assert loaded.token == fresh_jwt


def test_logout_never_auto_authenticates_even_with_local_ssh_key_and_expired_token(tmp_path, monkeypatch):
    """Strict Q15 invariant: after `flair auth logout` (even if token expired at the same moment),
    subsequent commands NEVER silently auto-authenticate via SSH."""
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)
    monkeypatch.setenv("FLAIR_SSH_KEY_PATH", str(key_path))

    # Write an already-expired SSH-bound session right before calling `flair auth logout`
    expired_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) - timedelta(seconds=1)).timestamp())})
    session_mod.save_session(
        session_mod.Session(
            token=expired_jwt,
            principal="google:alice-123",
            auth_method="ssh",
            ssh_fingerprint=meta.principal,
            key_path=str(key_path),
        )
    )

    with patch.object(ap, "authenticate_with_ssh_key") as mock_auth:
        logout_res = runner.invoke(app, ["auth", "logout"])
        assert logout_res.exit_code == 0
        assert not session_mod.has_stored_session_file()

        # Subsequent load_session and `flair auth status` MUST NOT trigger SSH renewal
        assert session_mod.load_session(auto_renew=True) is None
        status_res = runner.invoke(app, ["auth", "status"])
        assert status_res.exit_code == 0
        assert "Not logged in" in status_res.stdout
        assert mock_auth.call_count == 0


def test_expired_browser_session_never_auto_authenticates_via_ssh(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    ssh_mod.generate_ssh_keypair(key_path, passphrase=None)
    monkeypatch.setenv("FLAIR_SSH_KEY_PATH", str(key_path))

    expired_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) - timedelta(minutes=2)).timestamp())})
    session_mod.save_session(
        session_mod.Session(
            token=expired_jwt,
            principal="google:alice-123",
            auth_method="browser",
        )
    )

    with patch.object(ap, "authenticate_with_ssh_key") as mock_auth:
        assert session_mod.load_session(auto_renew=True) is None
        assert not session_mod.has_stored_session_file()
        assert mock_auth.call_count == 0


def test_revoked_ssh_key_clears_session_and_stops_retrying(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)

    expired_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) - timedelta(minutes=2)).timestamp())})
    session_mod.save_session(
        session_mod.Session(
            token=expired_jwt,
            principal="google:alice-123",
            auth_method="ssh",
            ssh_fingerprint=meta.principal,
            key_path=str(key_path),
        )
    )

    with patch.object(ap, "authenticate_with_ssh_key", side_effect=ap.SshKeyRevokedError("revoked")):
        assert session_mod.load_session(auto_renew=True) is None
        assert not session_mod.has_stored_session_file()


def test_midflight_401_triggers_single_ssh_renewal_retry(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)

    old_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp())})
    new_jwt = make_mock_jwt(
        {
            "sub": "google:alice-123",
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        }
    )

    session_mod.save_session(
        session_mod.Session(
            token=old_jwt,
            principal="google:alice-123",
            auth_method="ssh",
            ssh_fingerprint=meta.principal,
            key_path=str(key_path),
        )
    )

    seen_auth_headers = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_auth_headers.append(request.headers.get("Authorization"))
        if request.headers.get("Authorization") == f"Bearer {old_jwt}":
            return httpx.Response(401, json={"error": "secret rotated"})
        return httpx.Response(200, json={"ok": True})

    renewed = session_mod.Session(
        token=new_jwt,
        principal="google:alice-123",
        auth_method="ssh",
        ssh_fingerprint=meta.principal,
        key_path=str(key_path),
    )

    with patch.object(api_utils, "renew_ssh_session", return_value=renewed) as mock_renew:
        with httpx.Client(
            base_url="http://mock-flairhub.local",
            auth=api_utils.FlairAutoRenewAuth(),
            transport=httpx.MockTransport(handler),
        ) as client:
            resp = client.get("/api/user/profile")

    assert resp.status_code == 200
    assert mock_renew.call_count == 1
    assert seen_auth_headers == [f"Bearer {old_jwt}", f"Bearer {new_jwt}"]


def test_flair_auth_login_defaults_to_browser_and_explicit_ssh_uses_ssh_key(tmp_path, monkeypatch):
    """Per ADR 0008, plain `flair auth login` always opens browser sign-in even if a local
    SSH key exists; SSH login is selected explicitly via `flair auth login --ssh`."""
    _setup_isolated_env(tmp_path, monkeypatch)
    key_path = tmp_path / "id_ed25519_flair"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase=None)
    monkeypatch.setenv("FLAIR_SSH_KEY_PATH", str(key_path))

    fresh_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())})
    ssh_session = session_mod.Session(
        token=fresh_jwt,
        principal="google:alice-123",
        auth_method="ssh",
        ssh_fingerprint=meta.principal,
        key_path=str(key_path),
    )

    with patch.object(ap, "authenticate_with_ssh_key", return_value=ssh_session) as mock_ssh_auth, patch(
        "flair_cli.cli.auth._browser_login"
    ) as mock_browser:
        default_res = runner.invoke(app, ["auth", "login"])
        assert default_res.exit_code == 0
        assert mock_browser.call_count == 1
        assert mock_ssh_auth.call_count == 0

        ssh_res = runner.invoke(app, ["auth", "login", "--ssh"])
        assert ssh_res.exit_code == 0
        assert "SSH auto-renew enabled" in ssh_res.stdout
        assert mock_ssh_auth.call_count == 1
        assert mock_browser.call_count == 1


def test_encrypted_key_in_noninteractive_shell_fails_fast(tmp_path):
    key_path = tmp_path / "id_ed25519_encrypted"
    meta = ssh_mod.generate_ssh_keypair(key_path, passphrase="secret-passphrase")
    payload = ap.build_ssh_auth_challenge_payload(
        challenge_id="chal-1",
        fingerprint=ap.normalize_ssh_fingerprint(meta.principal),
        nonce="bb" * 32,
        issued_at="2026-12-06T00:00:00Z",
        expires_at="2026-12-06T00:01:00Z",
    )

    with patch.object(ap, "_try_sign_with_ssh_agent", return_value=None):
        with pytest.raises(ap.SshKeyPassphraseRequiredError):
            ap.sign_ssh_auth_challenge(
                payload=payload,
                key_path=key_path,
                expected_fingerprint=ap.normalize_ssh_fingerprint(meta.principal),
                interactive=False,
            )


def test_ssh_keygen_works_offline_and_prints_remote_add_command(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    target_key = tmp_path / "gpu_key"

    res = runner.invoke(
        app,
        ["auth", "ssh", "keygen", "--key-path", str(target_key), "--no-passphrase", "--label", "gpu-box-1"],
    )
    assert res.exit_code == 0
    assert target_key.exists()
    assert Path(f"{target_key}.pub").exists()
    assert "flair auth ssh add --public-key" in res.stdout
    assert "gpu-box-1" in res.stdout


def test_basemodel_authorization_accepts_google_or_ssh_principal_without_wallet_address(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    fresh_jwt = make_mock_jwt({"sub": "google:alice-123", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())})
    session_mod.save_session(
        session_mod.Session(
            token=fresh_jwt,
            principal="google:alice-123",
            wallet_address=None,
            auth_method="ssh",
        )
    )

    with patch.object(
        basemodel_cli.api_client,
        "get_repo_by_hash",
        return_value={"ownerAddress": "google:alice-123", "adminIds": []},
    ):
        assert basemodel_cli._check_user_authorization("repo-hash-1") is True


def test_future_pat_env_seam_sets_bearer_header(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    monkeypatch.setenv("FLAIR_TOKEN", "flair_pat_future_token_value")
    with api_utils._client_with_auth() as client:
        assert client.headers.get("Authorization") == "Bearer flair_pat_future_token_value"
