"""
Automated tests for Local Credential (username/email + password) CLI authentication,
pluggable SessionStore, locked Refresh Token rotation, single-device logout,
browser callback safety for `local:<uuid>`, and optional SSH commit attestation in push/seqpush.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from typer.testing import CliRunner

from flair_cli.api import utils as api_utils
from flair_cli.cli import auth as auth_cli
from flair_cli.cli import push as push_cli
from flair_cli.core import auth_providers as ap
from flair_cli.core import config as config_mod
from flair_cli.core import session as session_mod
from flair_cli.main import app
from tests.conftest import make_mock_jwt

pytestmark = pytest.mark.command
runner = CliRunner()


def _setup_isolated_env(tmp_path: Path, monkeypatch) -> Path:
    cfg_dir = tmp_path / ".flair"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("FLAIR_API_BASE", "http://mock-flairhub.local")
    monkeypatch.delenv("FLAIR_TOKEN", raising=False)
    monkeypatch.delenv("FLAIR_SSH_KEY_PATH", raising=False)
    monkeypatch.delenv("LOCAL_ACCESS_JWT_EXPIRES_IN_SECONDS", raising=False)
    return cfg_dir


def _mock_transport_client(handler):
    transport = httpx.MockTransport(handler)
    real_client_cls = httpx.Client

    def _factory(**kwargs):
        return real_client_cls(
            transport=transport,
            **{k: v for k, v in kwargs.items() if k != "transport"},
        )

    return _factory


def test_local_password_timeout_defaults_to_15_minutes_and_honors_env(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    assert config_mod.DEFAULT_CLI_PASSWORD_SESSION_TIMEOUT_MINUTES == 15
    cfg = config_mod.FlairConfig()
    assert config_mod.get_fallback_cli_password_session_timeout_minutes(cfg) == 15

    monkeypatch.setenv("LOCAL_ACCESS_JWT_EXPIRES_IN_SECONDS", "600")
    assert config_mod.get_fallback_cli_password_session_timeout_minutes(cfg) == 10


def test_password_login_with_username_and_password_flags(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    access_jwt = make_mock_jwt(
        {
            "sub": "local:user-uuid-1",
            "authMethod": "password",
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        }
    )
    refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))
    seen_payload = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/signin/password":
            seen_payload.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "sessionToken": access_jwt,
                        "refreshToken": "rt-initial-secret",
                        "refreshExpiresAt": refresh_exp,
                        "authMethod": "password",
                        "principal": "local:user-uuid-1",
                        "walletAddress": None,
                        "user": {
                            "username": "alice_ml",
                            "email": "alice@example.com",
                            "emailVerified": True,
                        },
                    },
                },
            )
        return httpx.Response(404)

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(handler)):
        res = runner.invoke(app, ["auth", "login", "--username", "alice_ml", "--password", "correct-horse-battery"])

    assert res.exit_code == 0, res.stdout
    assert seen_payload == {"identifier": "alice_ml", "password": "correct-horse-battery"}
    assert "Local Credential auto-refresh enabled" in res.stdout
    assert "alice_ml" in res.stdout
    assert "local:user-uuid-1" in res.stdout
    assert "rt-initial-secret" not in res.stdout
    assert "correct-horse-battery" not in res.stdout

    saved = session_mod.load_session_raw()
    assert saved is not None
    assert saved.auth_method == "password"
    assert saved.principal == "local:user-uuid-1"
    assert saved.username == "alice_ml"
    assert saved.email == "alice@example.com"
    assert saved.refresh_token == "rt-initial-secret"
    assert saved.refresh_expires_at == refresh_exp


def test_password_login_prompts_masked_password_and_supports_local_and_stdin(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    access_jwt = make_mock_jwt(
        {
            "sub": "local:user-uuid-2",
            "authMethod": "password",
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        }
    )
    refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/signin/password":
            calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "sessionToken": access_jwt,
                        "refreshToken": "rt-2",
                        "refreshExpiresAt": refresh_exp,
                        "principal": "local:user-uuid-2",
                        "user": {"username": "bob_ml", "email": "bob@example.com"},
                    },
                },
            )
        return httpx.Response(404)

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(handler)):
        # 1. --username without --password -> prompts for password
        r1 = runner.invoke(app, ["auth", "login", "-u", "bob_ml"], input="my-secret-pw\n")
        assert r1.exit_code == 0, r1.stdout

        # 2. --local with --force -> prompts for identifier and password
        r2 = runner.invoke(app, ["auth", "login", "--local", "--force"], input="bob@example.com\nmy-secret-pw\n")
        assert r2.exit_code == 0, r2.stdout

        # 3. --password-stdin with --force
        r3 = runner.invoke(
            app,
            ["auth", "login", "--username", "bob_ml", "--password-stdin", "--force"],
            input="stdin-secret-pw\n",
        )
        assert r3.exit_code == 0, r3.stdout

    assert calls == [
        {"identifier": "bob_ml", "password": "my-secret-pw"},
        {"identifier": "bob@example.com", "password": "my-secret-pw"},
        {"identifier": "bob_ml", "password": "stdin-secret-pw"},
    ]


def test_login_rejects_conflicting_auth_pathway_flags(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)

    r1 = runner.invoke(app, ["auth", "login", "--ssh", "--username", "alice"])
    assert r1.exit_code == 1
    assert "CONFLICTING_AUTH_OPTIONS" in r1.stdout

    r2 = runner.invoke(app, ["auth", "login", "--browser", "--local"])
    assert r2.exit_code == 1
    assert "CONFLICTING_AUTH_OPTIONS" in r2.stdout

    r3 = runner.invoke(app, ["auth", "login", "--username", "alice", "--password", "x", "--password-stdin"])
    assert r3.exit_code == 1
    assert "CONFLICTING_PASSWORD_INPUT" in r3.stdout


@pytest.mark.parametrize(
    "status_code,payload,expected_code_marker,expected_hint",
    [
        (401, {"success": False, "code": "INVALID_CREDENTIALS", "error": "Invalid credentials."}, "INVALID_CREDENTIALS", "Double-check"),
        (403, {"success": False, "code": "EMAIL_NOT_VERIFIED", "error": "Verify email first."}, "EMAIL_NOT_VERIFIED", "verification link"),
        (
            423,
            {"success": False, "code": "ACCOUNT_LOCKED", "error": "Locked.", "retryAfterSeconds": 125},
            "ACCOUNT_LOCKED",
            "2m 5s",
        ),
        (429, {"success": False, "code": "RATE_LIMITED", "error": "Too many attempts."}, "RATE_LIMITED", "Wait"),
    ],
)
def test_password_login_clear_structured_error_codes(
    tmp_path, monkeypatch, status_code, payload, expected_code_marker, expected_hint
):
    _setup_isolated_env(tmp_path, monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json=payload)

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(handler)):
        res = runner.invoke(app, ["auth", "login", "-u", "alice_ml", "-p", "secret-pass"])

    assert res.exit_code == 2
    assert expected_code_marker in res.stdout
    assert expected_hint in res.stdout
    assert "secret-pass" not in res.stdout


def test_expired_password_session_rotates_refresh_token_silently(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    expired_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) - timedelta(minutes=2)).timestamp())}
    )
    fresh_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())}
    )
    future_refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))

    session_mod.save_session(
        session_mod.Session(
            token=expired_jwt,
            principal="local:alice-1",
            expires_at="2020-01-01T00:00:00Z",
            auth_method="password",
            refresh_token="rt-old-1",
            refresh_expires_at=future_refresh_exp,
            username="alice_ml",
            email="alice@example.com",
        )
    )

    seen_refresh = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/refresh":
            body = json.loads(request.content.decode("utf-8"))
            seen_refresh.append(body["refreshToken"])
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": {
                        "sessionToken": fresh_jwt,
                        "refreshToken": "rt-rotated-2",
                        "refreshExpiresAt": future_refresh_exp,
                        "principal": "local:alice-1",
                        "user": {"username": "alice_ml", "email": "alice@example.com"},
                    },
                },
            )
        return httpx.Response(404)

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(handler)):
        loaded = session_mod.load_session(auto_renew=True)

    assert loaded is not None
    assert loaded.token == fresh_jwt
    assert loaded.refresh_token == "rt-rotated-2"
    assert seen_refresh == ["rt-old-1"]

    persisted = session_mod.load_session_raw()
    assert persisted is not None
    assert persisted.refresh_token == "rt-rotated-2"


def test_refresh_lock_double_check_avoids_resending_stale_refresh_token(tmp_path, monkeypatch):
    """If another CLI process already rotated session.json while we waited for the lock,
    `refresh_password_session` adopts the newly stored session without calling /auth/refresh."""
    _setup_isolated_env(tmp_path, monkeypatch)
    stale_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) - timedelta(minutes=2)).timestamp())}
    )
    already_rotated_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())}
    )
    future_refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))

    stale_session = session_mod.Session(
        token=stale_jwt,
        principal="local:alice-1",
        auth_method="password",
        refresh_token="rt-already-consumed",
        refresh_expires_at=future_refresh_exp,
    )
    # Simulate Process A having already written the rotated session to disk
    session_mod.save_session(
        session_mod.Session(
            token=already_rotated_jwt,
            principal="local:alice-1",
            auth_method="password",
            refresh_token="rt-fresh-from-process-a",
            refresh_expires_at=future_refresh_exp,
        )
    )

    network_called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal network_called
        network_called = True
        return httpx.Response(500)

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(handler)):
        result = ap.refresh_password_session(stale_session, save=True)

    assert network_called is False
    assert result.token == already_rotated_jwt
    assert result.refresh_token == "rt-fresh-from-process-a"


def test_midflight_401_triggers_single_password_refresh_retry(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    old_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=10)).timestamp())}
    )
    new_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())}
    )
    future_refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))

    session_mod.save_session(
        session_mod.Session(
            token=old_jwt,
            principal="local:alice-1",
            auth_method="password",
            refresh_token="rt-1",
            refresh_expires_at=future_refresh_exp,
            username="alice_ml",
        )
    )

    seen_headers = []

    def api_handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers.get("Authorization"))
        if request.headers.get("Authorization") == f"Bearer {old_jwt}":
            return httpx.Response(401, json={"error": "expired"})
        return httpx.Response(200, json={"ok": True})

    rotated = session_mod.Session(
        token=new_jwt,
        principal="local:alice-1",
        auth_method="password",
        refresh_token="rt-2",
        refresh_expires_at=future_refresh_exp,
        username="alice_ml",
    )

    with patch.object(api_utils, "renew_session", return_value=rotated) as mock_renew:
        with httpx.Client(
            base_url="http://mock-flairhub.local",
            auth=api_utils.FlairAutoRenewAuth(),
            transport=httpx.MockTransport(api_handler),
        ) as client:
            resp = client.get("/api/user/profile")

    assert resp.status_code == 200
    assert mock_renew.call_count == 1
    assert seen_headers == [f"Bearer {old_jwt}", f"Bearer {new_jwt}"]


def test_status_offline_and_refresh_reuse_detection(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    expired_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) - timedelta(minutes=1)).timestamp())}
    )
    future_refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))

    session_mod.save_session(
        session_mod.Session(
            token=expired_jwt,
            principal="local:alice-1",
            expires_at="2020-01-01T00:00:00Z",
            auth_method="password",
            refresh_token="rt-reused",
            refresh_expires_at=future_refresh_exp,
            username="alice_ml",
            email="alice@example.com",
        )
    )

    # 1. Offline status keeps valid Refresh Token session and exits 0
    off_res = runner.invoke(app, ["auth", "status", "--offline"])
    assert off_res.exit_code == 0, off_res.stdout
    normalized_out = " ".join(off_res.stdout.split())
    assert "alice_ml" in normalized_out
    assert "password (auto-refresh)" in normalized_out
    assert "will auto-refresh online" in normalized_out
    assert session_mod.has_stored_session_file()

    # 2. Online status hits REFRESH_TOKEN_REUSED -> clears session and exits 2 with clear warning
    def reuse_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/auth/refresh":
            return httpx.Response(
                401,
                json={
                    "success": False,
                    "code": "REFRESH_TOKEN_REUSED",
                    "error": "Refresh token reuse detected.",
                },
            )
        return httpx.Response(404)

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(reuse_handler)):
        on_res = runner.invoke(app, ["auth", "status"])

    assert on_res.exit_code == 2
    assert "REFRESH_TOKEN_REUSED" in on_res.stdout
    assert not session_mod.has_stored_session_file()


def test_logout_revokes_only_current_device_refresh_token_and_has_no_all_flag(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    fresh_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())}
    )
    future_refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))

    session_mod.save_session(
        session_mod.Session(
            token=fresh_jwt,
            principal="local:alice-1",
            auth_method="password",
            refresh_token="rt-device-only",
            refresh_expires_at=future_refresh_exp,
            username="alice_ml",
        )
    )

    seen_paths = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append((request.url.path, json.loads(request.content.decode("utf-8"))))
        return httpx.Response(200, json={"success": True})

    with patch.object(ap.httpx, "Client", side_effect=_mock_transport_client(handler)):
        res = runner.invoke(app, ["auth", "logout"])

    assert res.exit_code == 0, res.stdout
    assert seen_paths == [("/auth/logout", {"refreshToken": "rt-device-only"})]
    assert not session_mod.has_stored_session_file()
    assert session_mod.load_session(auto_renew=True) is None

    # CLI must NOT expose --all / cross-device logout authority
    all_res = runner.invoke(app, ["auth", "logout", "--all"])
    assert all_res.exit_code != 0


def test_ssh_setup_preserves_active_password_session(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)
    fresh_jwt = make_mock_jwt(
        {"sub": "local:alice-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())}
    )
    future_refresh_exp = session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7))
    session_mod.save_session(
        session_mod.Session(
            token=fresh_jwt,
            principal="local:alice-1",
            auth_method="password",
            refresh_token="rt-keep-me",
            refresh_expires_at=future_refresh_exp,
            username="alice_ml",
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/user/keys":
            return httpx.Response(
                200,
                json={"data": {"label": "laptop", "fingerprint": "SHA256:fakefp"}},
            )
        return httpx.Response(404)

    key_path = tmp_path / "id_ed25519_test"
    with patch.object(
        auth_cli,
        "_client_with_auth",
        side_effect=lambda: httpx.Client(base_url="http://mock-flairhub.local", transport=httpx.MockTransport(handler)),
    ), patch.object(ap, "authenticate_with_ssh_key") as mock_ssh_bind:
        res = runner.invoke(app, ["auth", "ssh", "setup", "--key-path", str(key_path), "--no-passphrase"])

    assert res.exit_code == 0, res.stdout
    assert mock_ssh_bind.call_count == 0
    assert "Active Local Credential session preserved" in res.stdout

    still_saved = session_mod.load_session_raw()
    assert still_saved is not None
    assert still_saved.auth_method == "password"
    assert still_saved.refresh_token == "rt-keep-me"


def test_browser_callback_accepts_local_principal_and_never_stores_query_refresh_token():
    auth_cli.CallbackHandler.token = None
    auth_cli.CallbackHandler.principal = None
    auth_cli.CallbackHandler.wallet = None
    auth_cli.CallbackHandler.username = None
    auth_cli.CallbackHandler.error = None

    fake_handler = SimpleNamespace(
        path="/callback?sessionToken=jwt-123&principal=local:abc-uuid&username=alice_ml&refreshToken=SHOULD_BE_IGNORED",
        _send_response=lambda *args, **kwargs: None,
    )
    auth_cli.CallbackHandler.do_GET(fake_handler)

    assert auth_cli.CallbackHandler.token == "jwt-123"
    assert auth_cli.CallbackHandler.principal == "local:abc-uuid"
    assert auth_cli.CallbackHandler.username == "alice_ml"
    assert not hasattr(auth_cli.CallbackHandler, "refresh_token")


def test_pluggable_session_store_seam_swaps_backend():
    class InMemorySessionStore:
        def __init__(self):
            self._s = None

        def exists(self) -> bool:
            return self._s is not None

        def load_raw(self):
            return self._s

        def save(self, s: session_mod.Session) -> None:
            self._s = s

        def clear(self) -> None:
            self._s = None

    original_store = session_mod.get_session_store()
    mem = InMemorySessionStore()
    try:
        session_mod.set_session_store(mem)
        assert not session_mod.has_stored_session_file()
        tok = make_mock_jwt({"sub": "local:mem-1", "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp())})
        session_mod.save_session(session_mod.Session(token=tok, principal="local:mem-1", auth_method="password"))
        assert session_mod.has_stored_session_file()
        loaded = session_mod.load_session(auto_renew=False)
        assert loaded is not None and loaded.principal == "local:mem-1"
        session_mod.clear_session()
        assert not session_mod.has_stored_session_file()
    finally:
        session_mod.set_session_store(original_store)


def test_resolve_optional_ssh_identity_returns_none_without_keys(tmp_path, monkeypatch):
    _setup_isolated_env(tmp_path, monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/user/keys":
            return httpx.Response(200, json={"data": []})
        return httpx.Response(404)

    client_factory = lambda: httpx.Client(
        base_url="http://mock-flairhub.local",
        transport=httpx.MockTransport(handler),
    )
    with patch.object(push_cli, "load_ssh_agent_identities", return_value=[]):
        identity = push_cli._resolve_optional_ssh_identity(client_factory)

    assert identity is None


def test_seqpush_succeeds_without_ssh_keys_and_omits_signature_fields(
    multi_actor_env,
    mock_zkp,
    dummy_pytorch_model,
    cli_runner,
):
    """End-to-end verification (ADR 0009): a Local Credential user with zero registered/local
    SSH keys can run `init -> add -> params -> zkp -> commit -> seqpush` and finalize commits
    via session-authenticated attestation without `commitSignature` or `sshKeyFingerprint`."""
    import os
    from unittest.mock import MagicMock

    actor_a = multi_actor_env["actor_a"]
    os.environ["FLAIR_CONFIG_DIR"] = str(actor_a["config"])
    os.chdir(actor_a["cwd"])

    # Bind a Local Credential (password) session for actor_a
    fresh_jwt = make_mock_jwt(
        {
            "sub": "local:password-only-user",
            "authMethod": "password",
            "exp": int((datetime.now(timezone.utc) + timedelta(minutes=15)).timestamp()),
        }
    )
    session_mod.save_session(
        session_mod.Session(
            token=fresh_jwt,
            principal="local:password-only-user",
            auth_method="password",
            refresh_token="rt-local-user",
            refresh_expires_at=session_mod.format_utc_iso(datetime.now(timezone.utc) + timedelta(days=7)),
            username="alice_local",
        )
    )

    repo_resp = {
        "id": "r-local",
        "hash": "r-local",
        "repoHash": "r-local",
        "name": "local-auth-repo",
        "metadata": {"framework": "PyTorch"},
    }
    with patch("flair_cli.cli.init.api_client.create_repo", return_value=repo_resp):
        init_res = cli_runner.invoke(app, ["init", "--name", "local-auth-repo", "--framework", "PyTorch", "--skip-base-model"])
        assert init_res.exit_code == 0, init_res.output

    repo_file = actor_a["cwd"] / ".flair" / "repo.json"
    rc = json.loads(repo_file.read_text(encoding="utf-8"))
    rc["baseModelHash"] = "bafyexistingbasemodel"
    repo_file.write_text(json.dumps(rc), encoding="utf-8")

    model_path = actor_a["cwd"] / "model.pt"
    dummy_pytorch_model(model_path)
    assert cli_runner.invoke(app, ["add"]).exit_code == 0
    assert cli_runner.invoke(app, ["params", "create", "--model", "model.pt", "--classes", "cat,dog"]).exit_code == 0
    assert cli_runner.invoke(app, ["zkp", "create", "--model", "model.pt"]).exit_code == 0
    assert cli_runner.invoke(app, ["commit", "-m", "Session-attested commit"]).exit_code == 0

    captured_finalize_payloads = []

    def mock_post(url, *args, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        url_str = str(url)
        if "commit/create/initiate" in url_str:
            resp.json.return_value = {
                "sessionId": "s-local-1",
                "initiateToken": make_mock_jwt({"jti": "nonce-local-1", "sub": "local:password-only-user"}),
            }
        elif "commit/create/zkml-check" in url_str:
            resp.json.return_value = {"unique": True, "zkmlToken": "zkml-tok"}
        elif "commit/create/zkml-upload" in url_str:
            resp.json.return_value = {"zkmlReceiptToken": "zkml-rcpt"}
        elif "commit/create/params-upload" in url_str:
            resp.json.return_value = {"paramsReceiptToken": "params-rcpt", "paramsIpfsId": "QmParams"}
        elif "commit/create/finalize" in url_str:
            captured_finalize_payloads.append(kwargs.get("json", {}))
            resp.json.return_value = {"data": {"status": "PENDING", "commitHash": "sha-session-commit-1"}}
        else:
            resp.json.return_value = {}
        return resp

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.post.side_effect = mock_post
    mock_client.get.return_value.status_code = 200
    mock_client.get.return_value.json.return_value = {"data": []}  # Zero SSH keys registered

    with patch("flair_cli.cli.push.load_ssh_agent_identities", return_value=[]), \
         patch("flair_cli.cli.push.api_client.get_repo_by_hash", return_value=repo_resp), \
         patch("flair_cli.cli.push.api_client.get_branch_by_name", return_value={"branchHash": "b-hash", "id": "b-id"}), \
         patch("flair_cli.cli.push._get_remote_latest_commit", return_value=None), \
         patch("flair_cli.cli.push._client_with_auth", return_value=mock_client):
        res_push = cli_runner.invoke(app, ["seqpush"])

    assert res_push.exit_code == 0, f"OUTPUT:\n{res_push.output}"
    assert "session-authenticated commit attestation" in " ".join(res_push.output.split())
    assert len(captured_finalize_payloads) == 1
    assert "commitSignature" not in captured_finalize_payloads[0]
    assert "sshKeyFingerprint" not in captured_finalize_payloads[0]

