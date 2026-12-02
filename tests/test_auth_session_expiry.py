"""
Regression tests for auth-session-expiry-mismatch.

Verifies:
1. Embedded token expiration (JWT `exp` or `universal` wallet `Expiration Time`) is
   the single source of truth for session validity, overriding any locally fabricated
   `expires_at` timestamp.
2. Clock-skew buffer (10s) is applied consistently with flair_frontend.
3. `flair auth login` derives `expires_at` from the token's `exp`, rejects already-expired
   callback tokens, and falls back to the canonical 30-minute default only for opaque tokens.
4. `flair auth status` checks local `exp` first (zero backend calls when expired),
   live-verifies via existing `GET /auth/identities` when locally valid, clears stale
   sessions and exits 2 on HTTP 401 or local expiry, and falls back gracefully offline.
5. Centralized error handler clears stale `session.json` on HTTP 401, while preserving
   `session.json` on HTTP 403 (RBAC denial).
6. Callback HTML page escapes untrusted error strings to prevent reflected XSS.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import httpx
import pytest
import typer

from flair_cli.cli.auth import CallbackHandler
from flair_cli.cli.utils.errors import handle_cli_exception
from flair_cli.core import config as config_mod
from flair_cli.core import session as session_mod
from flair_cli.main import app
from tests.conftest import make_mock_jwt

pytestmark = pytest.mark.command


def _b58encode(data: bytes) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    num = int.from_bytes(data, "big")
    encoded = []
    while num > 0:
        num, rem = divmod(num, 58)
        encoded.append(alphabet[rem])
    leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return ("1" * leading_zeros) + "".join(reversed(encoded))


def _make_universal_wallet_token(expiration_iso: str, pk: str = "WalletPubkey11111111111111111111111111111111") -> str:
    msg = (
        f"flair.dev wants you to sign in with your Solana account:\n{pk}\n\n"
        f"Clicking Sign or Approve verifies you own this wallet.\n\n"
        f"Action: signin\n"
        f"Expiration Time: {expiration_iso}\n"
    ).encode("utf-8")
    return f"universal{pk}.{_b58encode(msg)}.{_b58encode(b'mock-sig-bytes')}"


def _write_session(cfg_dir, token: str, expires_at: str, principal: str = "google:111456799806545722281"):
    session_file = cfg_dir / "session.json"
    session_file.write_text(
        json.dumps(
            {
                "token": token,
                "principal": principal,
                "wallet_address": None,
                "expires_at": expires_at,
            }
        ),
        encoding="utf-8",
    )
    return session_file


def test_load_session_rejects_expired_jwt_despite_future_local_expires_at(tmp_path, monkeypatch):
    """
    Bug reproduction: session.json has a locally stamped future `expires_at` (e.g. +7 days),
    while the embedded JWT `exp` claim is already in the past.
    Expected: load_session() returns None and deletes session.json.
    Actual before fix: load_session() trusted `expires_at` and returned the expired session.
    """
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    past_exp = int(time.time()) - 120
    expired_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": past_exp})
    session_file = _write_session(cfg_dir, expired_jwt, "2099-01-01T00:00:00Z")

    loaded = session_mod.load_session()
    assert loaded is None
    assert not session_file.exists()


def test_load_session_applies_10s_clock_skew_buffer_to_jwt_exp(tmp_path, monkeypatch):
    """JWT expiring within the 10-second clock-skew buffer must be treated as expired."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    near_exp = int(time.time()) + 5  # within 10s skew buffer
    near_expired_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": near_exp})
    session_file = _write_session(cfg_dir, near_expired_jwt, "2099-01-01T00:00:00Z")

    loaded = session_mod.load_session()
    assert loaded is None
    assert not session_file.exists()


def test_load_session_rejects_expired_universal_wallet_token(tmp_path, monkeypatch):
    """Legacy `universal` wallet tokens embed `Expiration Time`; expired ones must be rejected."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    past_iso = (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat().replace("+00:00", "Z")
    token = _make_universal_wallet_token(past_iso)
    session_file = _write_session(cfg_dir, token, "2099-01-01T00:00:00Z")

    loaded = session_mod.load_session()
    assert loaded is None
    assert not session_file.exists()


def test_login_derives_expires_at_from_jwt_exp_not_local_timeout(tmp_path, monkeypatch, cli_runner):
    """
    Bug reproduction: when frontend forwards a cached JWT with 12 minutes left,
    `flair auth login` previously ignored JWT `exp` and wrote `now + 168h`.
    Expected: saved `expires_at` matches the JWT's exact `exp` claim.
    """
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    expected_exp = int(time.time()) + 720  # 12 minutes remaining
    jwt_token = make_mock_jwt({"sub": "google:111456799806545722281", "exp": expected_exp})
    expected_iso = datetime.fromtimestamp(expected_exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")

    def trigger_callback():
        time.sleep(0.1)
        CallbackHandler.token = jwt_token
        CallbackHandler.principal = "google:111456799806545722281"
        CallbackHandler.wallet = None

    threading.Thread(target=trigger_callback, daemon=True).start()

    with patch("flair_cli.cli.auth.webbrowser.open"):
        res = cli_runner.invoke(app, ["auth", "login", "--no-browser", "--force"])

    assert res.exit_code == 0, res.output
    saved = json.loads((cfg_dir / "session.json").read_text(encoding="utf-8"))
    assert saved["expires_at"] == expected_iso


def test_login_rejects_already_expired_callback_jwt(tmp_path, monkeypatch, cli_runner):
    """If the browser callback returns an already-expired JWT, login must fail and not save it."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    expired_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": int(time.time()) - 60})

    def trigger_callback():
        time.sleep(0.1)
        CallbackHandler.token = expired_jwt
        CallbackHandler.principal = "google:111456799806545722281"
        CallbackHandler.wallet = None

    threading.Thread(target=trigger_callback, daemon=True).start()

    with patch("flair_cli.cli.auth.webbrowser.open"):
        res = cli_runner.invoke(app, ["auth", "login", "--no-browser", "--force"])

    assert res.exit_code != 0
    assert "expired" in res.output.lower()
    assert not (cfg_dir / "session.json").exists()


def test_default_fallback_timeout_matches_canonical_30_minutes(tmp_path, monkeypatch, cli_runner):
    """Canonical default session fallback must be 30 minutes (1800s), matching flairhub-backend."""
    default_cfg = config_mod.FlairConfig()
    assert default_cfg.session_timeout_minutes == 30

    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    def trigger_callback():
        time.sleep(0.1)
        CallbackHandler.token = "opaque-non-jwt-test-token"
        CallbackHandler.principal = "google:opaque-user"
        CallbackHandler.wallet = None

    threading.Thread(target=trigger_callback, daemon=True).start()

    before = datetime.now(timezone.utc)
    with patch("flair_cli.cli.auth.webbrowser.open"):
        res = cli_runner.invoke(app, ["auth", "login", "--no-browser", "--force"])
    after = datetime.now(timezone.utc)

    assert res.exit_code == 0, res.output
    saved = json.loads((cfg_dir / "session.json").read_text(encoding="utf-8"))
    saved_exp = datetime.fromisoformat(saved["expires_at"].replace("Z", "+00:00"))
    assert before + timedelta(minutes=29) <= saved_exp <= after + timedelta(minutes=31)


def test_auth_status_clears_session_and_exits_2_on_backend_401(tmp_path, monkeypatch, cli_runner):
    """
    When local JWT looks valid but backend rejects with 401 (e.g. rotated secret),
    `flair auth status` must clear session.json and exit 2.
    """
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    future_exp = int(time.time()) + 1800
    valid_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": future_exp})
    iso_exp = datetime.fromtimestamp(future_exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    session_file = _write_session(cfg_dir, valid_jwt, iso_exp)

    req = httpx.Request("GET", "https://backend.test/auth/identities")
    resp = httpx.Response(401, json={"error": {"message": "jwt expired"}}, request=req)
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.return_value = resp

    with patch("flair_cli.cli.auth._client_with_auth", return_value=mock_client):
        res = cli_runner.invoke(app, ["auth", "status"])

    assert res.exit_code == 2, res.output
    assert not session_file.exists()
    assert "flair auth login" in res.output.lower()


def test_auth_status_locally_expired_jwt_skips_backend_and_exits_2(tmp_path, monkeypatch, cli_runner):
    """Locally expired JWT must fail fast with exit code 2 and ZERO backend network calls."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    expired_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": int(time.time()) - 30})
    session_file = _write_session(cfg_dir, expired_jwt, "2099-01-01T00:00:00Z")

    mock_client_factory = MagicMock()
    with patch("flair_cli.cli.auth._client_with_auth", mock_client_factory):
        res = cli_runner.invoke(app, ["auth", "status"])

    assert res.exit_code == 2, res.output
    assert not session_file.exists()
    mock_client_factory.assert_not_called()


def test_auth_status_graceful_offline_fallback_and_offline_flag(tmp_path, monkeypatch, cli_runner):
    """When backend is unreachable or --offline is passed, status must fall back gracefully with exit 0."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    future_exp = int(time.time()) + 1800
    valid_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": future_exp})
    iso_exp = datetime.fromtimestamp(future_exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    session_file = _write_session(cfg_dir, valid_jwt, iso_exp)

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.get.side_effect = httpx.ConnectError("Network unreachable")

    with patch("flair_cli.cli.auth._client_with_auth", return_value=mock_client):
        res_fallback = cli_runner.invoke(app, ["auth", "status"])

    assert res_fallback.exit_code == 0, res_fallback.output
    assert "google:111456799806545722281" in res_fallback.output
    assert "offline" in res_fallback.output.lower()
    assert session_file.exists()

    mock_client_factory = MagicMock()
    with patch("flair_cli.cli.auth._client_with_auth", mock_client_factory):
        res_offline = cli_runner.invoke(app, ["auth", "status", "--offline"])

    assert res_offline.exit_code == 0, res_offline.output
    mock_client_factory.assert_not_called()


def test_handle_cli_exception_clears_session_on_401_only_not_403(tmp_path, monkeypatch):
    """HTTP 401 must purge stale session.json so `flair auth login` works without --force; 403 must keep it."""
    cfg_dir = tmp_path / "cfg"
    cfg_dir.mkdir()
    monkeypatch.setenv("FLAIR_CONFIG_DIR", str(cfg_dir))

    future_exp = int(time.time()) + 1800
    valid_jwt = make_mock_jwt({"sub": "google:111456799806545722281", "exp": future_exp})
    iso_exp = datetime.fromtimestamp(future_exp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    session_file = _write_session(cfg_dir, valid_jwt, iso_exp)

    req_403 = httpx.Request("POST", "https://backend.test/repo/hash/abc/basemodel/upload")
    resp_403 = httpx.Response(403, json={"error": {"message": "Forbidden"}}, request=req_403)
    with pytest.raises(typer.Exit) as exc_403:
        handle_cli_exception(httpx.HTTPStatusError("403", request=req_403, response=resp_403), context="Base model upload")
    assert exc_403.value.exit_code == 2
    assert session_file.exists(), "HTTP 403 (RBAC) must NOT clear a valid authenticated session"

    req_401 = httpx.Request("POST", "https://backend.test/repo/hash/abc/basemodel/upload")
    resp_401 = httpx.Response(401, json={"error": {"message": "jwt expired"}}, request=req_401)
    with pytest.raises(typer.Exit) as exc_401:
        handle_cli_exception(httpx.HTTPStatusError("401", request=req_401, response=resp_401), context="Base model upload")
    assert exc_401.value.exit_code == 2
    assert not session_file.exists(), "HTTP 401 must clear stale session.json"


def test_callback_response_escapes_html_error_payload():
    """Security regression: callback error page must escape HTML/script payloads."""
    captured = bytearray()

    class DummyHandler(CallbackHandler):
        def __init__(self):
            self.wfile = self

        def send_response(self, code, message=None):
            pass

        def send_header(self, keyword, value):
            pass

        def end_headers(self):
            pass

        def write(self, data: bytes):
            captured.extend(data)

    handler = DummyHandler()
    handler._send_response("Authentication failed", "<script>alert(1)</script>", success=False)
    html_output = captured.decode("utf-8")
    assert "<script>alert(1)</script>" not in html_output
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_output
