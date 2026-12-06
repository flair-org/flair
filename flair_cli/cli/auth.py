"""
Auth commands (Browser OAuth/Wallet/Local callback, CLI Local Credential username/password
with rotating Refresh Tokens, SSH challenge-response, and SSH Auth Key management).

Design (ADR 0007, ADR 0008):
- Default CLI login (`flair auth login`): Browser sign-in via local callback server
  (OAuth, Solana Wallet, or Local Credential in FlairHub UI), issuing a short-lived
  Session Token (`auth_method == "browser"`).
- Direct Local Credential login (`flair auth login --username <id> [--password <pw>]` /
  `--local`): Authenticates directly via `POST /auth/signin/password`, minting a 15-minute
  HS256 Session Token + rotating Refresh Token (`auth_method == "password"`) that
  auto-refreshes transparently under an inter-process lock.
- Explicit SSH CLI login (`flair auth login --ssh`): SSH Key Challenge-Response
  (`POST /auth/ssh/challenge` -> `flair-ssh-auth-v1` Ed25519 sign -> `POST /auth/ssh/verify`),
  minting auto-renewing 15-minute Session Tokens (`auth_method == "ssh"`).
- Strict logout invariant: `flair auth logout` revokes only the current machine's Refresh
  Token family (best-effort for password sessions) and deletes local `session.json`.
  Subsequent commands NEVER silently auto-authenticate when logged out or when a browser
  session expires.
"""
from __future__ import annotations
from typing import Optional
import html as html_mod
import sys
import httpx
import typer
from rich.console import Console
from rich.table import Table
from rich import print as rprint
from pathlib import Path
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, urlencode, urlunparse
import threading
import webbrowser
import time
import os
import json

from ..core import session as session_mod
from ..core import config as config_mod
from ..core import ssh as ssh_mod
from ..core import auth_providers as auth_providers_mod
from ..api.client import verify_auth
from ..api.utils import _client_with_auth
from .utils.errors import handle_cli_exception
from .utils.commit_signing import load_ssh_agent_identities

app = typer.Typer()
ssh_app = typer.Typer(help="SSH key setup and environment helpers")
console = Console()

app.add_typer(ssh_app, name="ssh", help="SSH key setup and environment helpers")


def _get_auth_url(auth_url_override: str | None = None) -> str:
    """
    Resolve auth URL with precedence:
    1. Command-line override (--auth-url)
    2. Environment variable (FLAIR_AUTH_URL)
    3. Config file (~/.flair/config.yaml)
    4. Built-in default (localhost:5173 for dev)
    
    Returns the shared auth frontend URL (e.g., http://localhost:5173/signin)
    """
    # Tier 1: CLI override
    if auth_url_override:
        return auth_url_override.rstrip("/")
    
    # Tier 2: Environment variable
    env_url = os.environ.get("FLAIR_AUTH_URL")
    if env_url:
        return env_url.rstrip("/")
    
    # Tier 3: Config file
    cfg = config_mod.load_config()
    if cfg.auth_url:
        return cfg.auth_url.rstrip("/")

    # # No config found
    # raise RuntimeError(
    #     "No auth URL configured. Set one of:\n"
    #     "  - FLAIR_AUTH_URL environment variable\n"
    #     "  - flair config set --auth-url <url>\n"
    #     "  - flair auth login --auth-url <url>"
    # )
    
    # Should not reach here since FlairConfig has a default, but just in case
    return "http://localhost:5173/signin"


def _resolve_ssh_key_path(key_path_override: str | None = None) -> Path:
    return config_mod.resolve_ssh_key_path(key_path_override=key_path_override)


@ssh_app.command("keygen")
def ssh_keygen(
    key_path: str = typer.Option(None, "--key-path", help="SSH private key path to create"),
    passphrase: str = typer.Option(None, "--passphrase", help="Optional passphrase to encrypt the SSH key", hide_input=True),
    no_passphrase: bool = typer.Option(False, "--no-passphrase", help="Generate an unencrypted SSH key (ideal for headless GPU servers)"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Overwrite an existing SSH key at the target path"),
    label: str = typer.Option(None, "--label", help="Suggested machine label for remote registration (defaults to hostname)"),
):
    """Generate a local Flair Ed25519 SSH Auth Key offline (no backend login required).

    Ideal for headless remote GPU servers: run `flair auth ssh keygen` on the remote
    machine, then register the printed public key from any authenticated CLI via
    `flair auth ssh add`.
    """
    resolved_key_path = _resolve_ssh_key_path(key_path)
    machine_label = (label or ssh_mod.default_machine_label()).strip()

    if not no_passphrase and passphrase is None:
        passphrase = typer.prompt("Enter SSH key passphrase", hide_input=True, confirmation_prompt=True)

    if no_passphrase:
        passphrase = None

    try:
        metadata = ssh_mod.generate_ssh_keypair(resolved_key_path, passphrase=passphrase, overwrite=overwrite)
    except FileExistsError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    except Exception as exc:
        console.print(f"[red]Failed to generate SSH key: {exc}[/red]")
        raise typer.Exit(code=1)

    console.print("[green]✓ Local Flair SSH Auth Key generated[/green]")
    console.print(f"[dim]Private key:[/dim] {metadata.key_path}")
    console.print(f"[dim]Public key:[/dim]  {metadata.public_key_path}")
    console.print(f"[dim]Fingerprint:[/dim] {metadata.principal}")
    console.print("\n[bold]Public key (register this from any authenticated Flair CLI):[/bold]")
    console.print(metadata.public_key)
    console.print("\n[dim]Run on an already-authenticated machine:[/dim]")
    console.print(f'  flair auth ssh add --public-key "{metadata.public_key}" --label "{machine_label}"')
    console.print("[dim]Then on this machine run:[/dim]")
    console.print("  flair auth login --ssh")


@ssh_app.command("setup")
def ssh_setup(
    key_path: str = typer.Option(None, "--key-path", help="SSH private key path to create or reuse"),
    passphrase: str = typer.Option(None, "--passphrase", help="Optional passphrase to encrypt the SSH key", hide_input=True),
    no_passphrase: bool = typer.Option(False, "--no-passphrase", help="Generate an unencrypted SSH key"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Overwrite an existing SSH key at the target path"),
    label: str = typer.Option(None, "--label", help="Machine label stored with this SSH Auth Key (defaults to hostname)"),
):
    """Generate and register a Flair SSH Auth Key for long-term CLI auth and commit signing.

    By default this creates a dedicated Flair key at ~/.ssh/id_ed25519_flair, registers
    the public key with FlairHub, and binds your local CLI session to SSH auto-renewal.
    """
    resolved_key_path = _resolve_ssh_key_path(key_path)
    machine_label = (label or ssh_mod.default_machine_label()).strip()

    if not no_passphrase and passphrase is None:
        passphrase = typer.prompt("Enter SSH key passphrase", hide_input=True, confirmation_prompt=True)

    if no_passphrase:
        passphrase = None

    try:
        metadata = ssh_mod.generate_ssh_keypair(resolved_key_path, passphrase=passphrase, overwrite=overwrite)
    except FileExistsError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1)
    except Exception as exc:
        console.print(f"[red]Failed to generate SSH key: {exc}[/red]")
        raise typer.Exit(code=1)

    try:
        with _client_with_auth() as client:
            response = client.post(
                "/api/user/keys",
                json={"publicKey": metadata.public_key, "label": machine_label},
            )
            response.raise_for_status()
            registered_key = response.json().get("data", {})
    except typer.Exit:
        raise
    except Exception as exc:
        console.print(f"[yellow]Note: SSH keypair was saved locally to {metadata.key_path}[/yellow]")
        handle_cli_exception(exc, context="SSH key registration", endpoint="/user/keys", default_exit_code=1)

    console.print("[green]✓ SSH key setup complete[/green]")
    console.print(f"[dim]Private key:[/dim] {metadata.key_path}")
    console.print(f"[dim]Public key:[/dim] {metadata.public_key_path}")
    console.print(f"[dim]Label:[/dim] {registered_key.get('label') or machine_label}")
    console.print(f"[dim]Flair principal:[/dim] {metadata.principal}")
    if registered_key.get("fingerprint"):
        console.print(f"[dim]Backend fingerprint:[/dim] {registered_key.get('fingerprint')}")

    # Preserve active Local Credential (password) sessions instead of silently switching to SSH auth;
    # users can opt into SSH login explicitly via `flair auth login --ssh`.
    existing_raw_session = session_mod.load_session_raw()
    if existing_raw_session and existing_raw_session.auth_method == "password":
        console.print(
            "[dim]Active Local Credential session preserved (SSH key registered for commit signing). "
            "Run 'flair auth login --ssh' if you also want to switch CLI authentication to SSH.[/dim]"
        )
        return

    # Immediately bind the local CLI session to SSH auto-renewal when possible
    # (unencrypted keys bind silently; encrypted keys bind seamlessly once loaded in ssh-agent).
    try:
        bound_session = auth_providers_mod.authenticate_with_ssh_key(
            key_path=resolved_key_path,
            interactive=False,
            save=True,
        )
        console.print(
            f"[green]✓ Long-term SSH CLI authentication enabled[/green] "
            f"[dim](principal: {bound_session.principal}, auto-renewing 15-min Session Token)[/dim]"
        )
    except auth_providers_mod.SshKeyPassphraseRequiredError:
        console.print(
            "[dim]Next:[/dim] run 'flair auth ssh env' to load your encrypted key into ssh-agent, "
            "then run 'flair auth login --ssh' to activate silent auto-renewal."
        )
    except Exception:
        console.print(
            "[dim]Next:[/dim] run 'flair auth ssh env' to load your key into ssh-agent, "
            "or 'flair auth login --ssh' to switch to long-term SSH authentication."
        )


@ssh_app.command("add")
def ssh_add(
    public_key: str = typer.Option(None, "--public-key", help="OpenSSH ssh-ed25519 public key string to register"),
    public_key_file: Path = typer.Option(None, "--public-key-file", help="Path to a .pub file containing an ssh-ed25519 public key"),
    label: str = typer.Option(None, "--label", help="Machine label for this key (e.g. 'gpu-box-1')"),
):
    """Register an SSH Auth Key public key with FlairHub (supports headless remote machines)."""
    resolved_pub: Optional[str] = None
    if public_key:
        resolved_pub = public_key.strip()
    elif public_key_file:
        expanded = public_key_file.expanduser()
        if not expanded.exists():
            console.print(f"[red]Public key file not found: {expanded}[/red]")
            raise typer.Exit(code=1)
        resolved_pub = expanded.read_text(encoding="utf-8").strip()
    else:
        default_pub = Path(f"{_resolve_ssh_key_path(None)}.pub")
        if default_pub.exists():
            resolved_pub = default_pub.read_text(encoding="utf-8").strip()

    if not resolved_pub:
        console.print("[red]Provide --public-key or --public-key-file (or generate a default key first).[/red]")
        raise typer.Exit(code=1)

    payload: dict[str, str] = {"publicKey": resolved_pub}
    if label and label.strip():
        payload["label"] = label.strip()

    try:
        with _client_with_auth() as client:
            response = client.post("/api/user/keys", json=payload)
            response.raise_for_status()
            registered = response.json().get("data", {})
    except typer.Exit:
        raise
    except Exception as exc:
        handle_cli_exception(exc, context="SSH key registration", endpoint="/user/keys", default_exit_code=1)

    console.print("[green]✓ SSH Auth Key registered[/green]")
    if registered.get("id"):
        console.print(f"[dim]Key ID:[/dim] {registered['id']}")
    if registered.get("label"):
        console.print(f"[dim]Label:[/dim] {registered['label']}")
    if registered.get("fingerprint"):
        console.print(f"[dim]Fingerprint:[/dim] {registered['fingerprint']}")


@ssh_app.command("list")
def ssh_list():
    """List all SSH Auth Keys registered to your FlairHub account."""
    try:
        with _client_with_auth() as client:
            response = client.get("/api/user/keys")
            response.raise_for_status()
            keys = response.json().get("data", [])
    except typer.Exit:
        raise
    except Exception as exc:
        handle_cli_exception(exc, context="List SSH keys", endpoint="/user/keys", default_exit_code=1)

    if not keys:
        console.print("[yellow]No SSH Auth Keys registered. Run 'flair auth ssh setup' to register one.[/yellow]")
        return

    table = Table(title="Registered Flair SSH Auth Keys")
    table.add_column("ID", style="dim")
    table.add_column("Label", style="cyan")
    table.add_column("Fingerprint", style="green")
    table.add_column("Created", style="dim")
    table.add_column("Last Used", style="dim")

    for item in keys:
        table.add_row(
            str(item.get("id") or "-"),
            str(item.get("label") or "-"),
            str(item.get("fingerprint") or "-"),
            str(item.get("createdAt") or "-"),
            str(item.get("lastUsedAt") or "never"),
        )

    console.print(table)


@ssh_app.command("revoke")
def ssh_revoke(
    key_id_or_fingerprint: str = typer.Argument(..., help="Registered SSH key ID or SHA256 fingerprint to revoke"),
):
    """Revoke a registered SSH Auth Key from your FlairHub account."""
    clean_target = key_id_or_fingerprint.strip()
    if clean_target.lower().startswith("ssh:"):
        clean_target = clean_target[4:].strip()

    try:
        with _client_with_auth() as client:
            response = client.delete(f"/api/user/keys/{clean_target}")
            response.raise_for_status()
    except typer.Exit:
        raise
    except Exception as exc:
        handle_cli_exception(exc, context="Revoke SSH key", endpoint="/user/keys", default_exit_code=1)

    # If the revoked key matches this machine's active SSH session, clear local session immediately.
    raw_session = session_mod.load_session_raw()
    if raw_session and raw_session.auth_method == "ssh" and raw_session.ssh_fingerprint:
        active_fp = auth_providers_mod.normalize_ssh_fingerprint(raw_session.ssh_fingerprint)
        if active_fp == auth_providers_mod.normalize_ssh_fingerprint(clean_target):
            session_mod.clear_session()
            console.print("[dim]Local SSH-bound session cleared.[/dim]")

    console.print(f"[green]✓ Revoked SSH Auth Key:[/green] {clean_target}")


@ssh_app.command("env")
def ssh_env(
    shell: Optional[str] = typer.Option(None, "--shell", help="Shell format for the activation snippet (powershell, cmd, bash). Auto-detected if omitted."),
    key_path: str = typer.Option(None, "--key-path", help="SSH private key path to activate"),
    output: str = typer.Option(None, "--output", help="Write the activation snippet to a file instead of stdout"),
):
    """Generate a shell snippet that starts ssh-agent and loads the Flair SSH key.

    The snippet uses standard ssh-agent / ssh-add commands and does not rely on
    Flair-specific environment variables.
    """
    resolved_key_path = _resolve_ssh_key_path(key_path)
    active_shell = shell if shell else ssh_mod.detect_shell()
    snippet = ssh_mod.build_activation_script(shell=active_shell, key_path=resolved_key_path)

    if output:
        output_path = Path(output).expanduser()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(snippet + "\n", encoding="utf-8")
        console.print(f"[green]✓ Wrote SSH activation script to {output_path}[/green]")
        console.print("[dim]Run, source, or dot-source that file in the same shell session to start ssh-agent and load the key.[/dim]")
        return

    console.print(snippet)
    console.print("[dim]Run, source, or dot-source the snippet in the same shell session to start ssh-agent and load the key.[/dim]")


@ssh_app.command("status")
def ssh_status():
    """Show the current SSH setup and commit-signing readiness."""
    current_key_path = _resolve_ssh_key_path(None)
    agent_identities = load_ssh_agent_identities()
    current_session = session_mod.load_session()
    principal = current_session.principal if current_session else None
    public_key_path = Path(f"{current_key_path}.pub")

    backend_key_count = 0
    try:
        with _client_with_auth() as client:
            response = client.get("/api/user/keys")
            response.raise_for_status()
            backend_key_count = len(response.json().get("data", []))
    except Exception:
        backend_key_count = 0

    table = Table(title="Flair SSH Status")
    table.add_column("Item", style="cyan")
    table.add_column("Value", style="green")

    table.add_row("SSH key path", str(current_key_path))
    table.add_row("SSH public key", str(public_key_path))
    table.add_row("SSH agent loaded keys", str(len(agent_identities)))
    table.add_row("Registered Flair SSH keys", str(backend_key_count))
    table.add_row("Session principal", principal or "not logged in")
    table.add_row("Default key exists", "yes" if current_key_path.exists() else "no")

    console.print(table)


class CallbackHandler(BaseHTTPRequestHandler):
    """HTTP handler for the browser authentication callback endpoint."""
    
    # Class variables to store the received token
    token = None
    principal = None
    wallet = None
    username = None
    error = None
    
    def do_GET(self):
        """Handle the redirect from the auth frontend."""
        parsed = urlparse(self.path)
        query_params = parse_qs(parsed.query)
        
        # OAuth and Local Credential return sessionToken/principal; wallet auth returns token/wallet.
        # Security invariant (ADR 0008): never accept refreshToken over localhost URL query params.
        token_list = query_params.get('sessionToken', []) or query_params.get('token', [])
        principal_list = query_params.get('principal', [])
        wallet_list = query_params.get('wallet', [])
        username_list = query_params.get('username', [])
        error_list = query_params.get('error', [])
        
        if error_list:
            CallbackHandler.error = error_list[0]
            self._send_response(
                "Authentication failed",
                error_list[0],
                success=False,
            )
            return
        
        identity_list = principal_list or wallet_list
        if token_list and identity_list:
            CallbackHandler.token = token_list[0]
            CallbackHandler.principal = identity_list[0]
            CallbackHandler.wallet = wallet_list[0] if wallet_list else None
            CallbackHandler.username = username_list[0] if username_list else None
            self._send_response(
                "Authentication successful",
                "You are signed in to Flair. You can close this window and return to your terminal.",
            )
        else:
            CallbackHandler.error = "Missing token or principal in callback"
            self._send_response(
                "Authentication incomplete",
                "The callback did not contain the required authentication details.",
                success=False,
            )
    
    def _send_response(self, title: str, message: str, success: bool = True):
        """Send a small, self-contained browser callback page."""
        safe_title = html_mod.escape(title)
        safe_message = html_mod.escape(message)
        accent = "#55d6a6" if success else "#ff7d8a"
        icon = "&#10003;" if success else "!"
        html = f"""<!doctype html>
<html lang="en">
<head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Flair | {safe_title}</title>
    <style>
        :root {{ color-scheme: dark; }}
        * {{ box-sizing: border-box; }}
        body {{
            margin: 0;
            min-height: 100vh;
            display: grid;
            place-items: center;
            padding: 24px;
            background: #10131a;
            color: #f4f7fb;
            font-family: "Segoe UI", system-ui, sans-serif;
        }}
        .panel {{
            width: min(100%, 460px);
            padding: 42px 36px;
            text-align: center;
            background: #191e28;
            border: 1px solid #2c3545;
            border-radius: 18px;
            box-shadow: 0 24px 70px rgba(0, 0, 0, .36);
        }}
        .brand {{
            margin-bottom: 28px;
            color: #9ca9bc;
            font-size: 12px;
            font-weight: 700;
            letter-spacing: .18em;
            text-transform: uppercase;
        }}
        .icon {{
            width: 64px;
            height: 64px;
            margin: 0 auto 22px;
            display: grid;
            place-items: center;
            border: 1px solid {accent};
            border-radius: 50%;
            color: {accent};
            font-size: 30px;
            font-weight: 700;
        }}
        h1 {{ margin: 0; font-size: 25px; line-height: 1.2; }}
        p {{ margin: 14px 0 0; color: #aeb8c7; font-size: 15px; line-height: 1.6; }}
        .hint {{ margin-top: 28px; color: #738096; font-size: 12px; }}
    </style>
</head>
<body>
    <main class="panel" role="status">
        <div class="brand">Flair CLI</div>
        <div class="icon" aria-hidden="true">{icon}</div>
        <h1>{safe_title}</h1>
        <p>{safe_message}</p>
        <p class="hint">You can safely close this tab.</p>
    </main>
</body>
</html>"""
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.end_headers()
        self.wfile.write(html.encode('utf-8'))
    
    def log_message(self, format, *args):
        """Suppress default logging."""
        pass


def _browser_login(
    auth_url: str | None,
    open_browser: bool,
    force: bool,
):
    """Run a browser authentication flow and receive its callback token."""
    try:
        # Check if valid session already exists
        if not force:
            existing_session = session_mod.load_session()
            if existing_session:
                console.print("✓ [bold green]You are already logged in[/bold green]")
                console.print(f"Principal: [bold]{existing_session.principal or existing_session.wallet_address}[/bold]")
                console.print(f"Session expires at: {existing_session.expires_at}")
                console.print("[dim]Use --force to re-authenticate[/dim]")
                return
        
        # Resolve auth URL with precedence
        resolved_auth_url = _get_auth_url(auth_url)
        
        # Resolve fallback timeout (used strictly for opaque tokens without embedded exp)
        cfg = config_mod.load_config()
        fallback_timeout_minutes = config_mod.get_fallback_session_timeout_minutes(cfg)
        
        # Reset callback handler state
        CallbackHandler.token = None
        CallbackHandler.principal = None
        CallbackHandler.wallet = None
        CallbackHandler.username = None
        CallbackHandler.error = None
        
        # Start callback server to get a port
        server = HTTPServer(('localhost', 0), CallbackHandler)
        callback_port = server.server_port
        callback_url = f"http://localhost:{callback_port}/callback"
        
        # Start server in background thread
        server_thread = threading.Thread(target=server.serve_forever, daemon=True)
        server_thread.daemon = True
        server_thread.start()
        
        console.print(f"[dim]Callback server listening on {callback_url}[/dim]")
        
        # `cli_redirect` is the current callback contract. Keep `redirect_uri`
        # during the transition so older deployed frontend builds can still
        # complete the CLI login flow.
        parsed_auth_url = urlparse(resolved_auth_url)
        query = parse_qs(parsed_auth_url.query)
        query["cli_redirect"] = [callback_url]
        query["redirect_uri"] = [callback_url]
        auth_url_with_redirect = urlunparse(parsed_auth_url._replace(query=urlencode(query, doseq=True)))
        
        if open_browser:
            webbrowser.open(auth_url_with_redirect)
            console.print(f"[green]✓ Browser opened to auth page[/green]")
        else:
            console.print(f"[green]Please visit:[/green] {auth_url_with_redirect}")
        
        console.print("[dim]Waiting for authentication (timeout: 5 min)...[/dim]")
        
        # Wait for callback (with timeout)
        start_time = time.time()
        timeout = 300
        while time.time() - start_time < timeout:
            if CallbackHandler.token and CallbackHandler.principal:
                server.shutdown()
                
                # Derive expiration from the token's embedded expiry (fallback only for opaque tokens)
                expires_dt, _ = session_mod.resolve_session_expiry(
                    CallbackHandler.token,
                    fallback_minutes=fallback_timeout_minutes,
                )
                if session_mod.is_expiry_passed(expires_dt):
                    console.print(
                        "[bold red]Authentication failed:[/bold red] Received an already-expired session token from the browser.",
                        style="bold red",
                    )
                    console.print(
                        "[yellow]Sign out in the browser auth page and sign in again, then re-run 'flair auth login'.[/yellow]"
                    )
                    raise typer.Exit(code=1)

                expires_at_str = session_mod.format_utc_iso(expires_dt)
                
                # Save session with authoritative expiration
                s = session_mod.Session(
                    token=CallbackHandler.token,
                    principal=CallbackHandler.principal,
                    wallet_address=CallbackHandler.wallet,
                    username=CallbackHandler.username,
                    expires_at=expires_at_str,
                    auth_method="browser",
                )
                session_mod.save_session(s)
                console.print("✓ [bold green]Login successful[/bold green]")
                if CallbackHandler.username:
                    console.print(f"Username: [bold]{CallbackHandler.username}[/bold]")
                console.print(f"Principal: [bold]{CallbackHandler.principal}[/bold]")
                console.print(f"Auth method: [dim]browser[/dim]")
                console.print(f"Session expires at: [dim]{expires_at_str}[/dim]")
                return
            
            if CallbackHandler.error:
                server.shutdown()
                console.print(f"[bold red]Authentication failed:[/bold red] {CallbackHandler.error}", style="bold red")
                raise typer.Exit(code=1)
            
            time.sleep(0.1)
        
        server.shutdown()
        console.print("[bold red]Authentication timeout (5 minutes)[/bold red]")
        raise typer.Exit(code=1)

    except typer.Exit:
        raise
    except RuntimeError as e:
        console.print(f"[bold red]Error:[/bold red] {e}")
        raise typer.Exit(code=1)
    except Exception as e:
        console.print(f"[bold red]Login failed:[/bold red] {e}", style="bold red")
        raise typer.Exit(code=1)


def _ssh_login(
    key_path: str | None,
    force: bool,
    fallback_to_browser: bool = False,
    auth_url: str | None = None,
    open_browser: bool = True,
):
    """Authenticate via SSH Key Challenge-Response and bind long-term auto-renewal."""
    if not force:
        existing_session = session_mod.load_session(auto_renew=False)
        if existing_session:
            console.print("✓ [bold green]You are already logged in[/bold green]")
            console.print(f"Principal: [bold]{existing_session.principal or existing_session.wallet_address}[/bold]")
            console.print(f"Auth method: [dim]{existing_session.auth_method}[/dim]")
            console.print(f"Session expires at: {existing_session.expires_at}")
            console.print("[dim]Use --force to re-authenticate[/dim]")
            return

    resolved_key_path = _resolve_ssh_key_path(key_path)
    try:
        s = auth_providers_mod.authenticate_with_ssh_key(key_path=resolved_key_path, save=True)
        console.print("✓ [bold green]Login successful (SSH auto-renew enabled)[/bold green]")
        console.print(f"Principal: [bold]{s.principal or s.wallet_address}[/bold]")
        if s.ssh_fingerprint:
            console.print(f"SSH key: [dim]{s.ssh_fingerprint}[/dim]")
        console.print(f"Session token expires at: [dim]{s.expires_at} (auto-renews transparently)[/dim]")
        return
    except auth_providers_mod.SshKeyRevokedError as exc:
        if fallback_to_browser:
            console.print(
                f"[yellow]Local SSH key at {resolved_key_path} is not registered on FlairHub ({exc}). "
                "Falling back to browser sign-in...[/yellow]"
            )
            return _browser_login(auth_url=auth_url, open_browser=open_browser, force=force)
        console.print(f"[bold red]SSH authentication failed:[/bold red] {exc}")
        console.print(
            "[yellow]Register this key first via 'flair auth ssh setup' (on an interactive machine) "
            "or 'flair auth ssh add --public-key ...' (from an authenticated machine).[/yellow]"
        )
        raise typer.Exit(code=2)
    except auth_providers_mod.SshKeyNotFoundError as exc:
        console.print(f"[bold red]SSH key not found:[/bold red] {exc}")
        console.print("[yellow]Run 'flair auth ssh setup' or 'flair auth ssh keygen' to create a Flair SSH Auth Key.[/yellow]")
        raise typer.Exit(code=1)
    except auth_providers_mod.SshKeyPassphraseRequiredError as exc:
        console.print(f"[bold red]SSH authentication failed:[/bold red] {exc}")
        raise typer.Exit(code=2)
    except auth_providers_mod.SshAuthError as exc:
        console.print(f"[bold red]SSH authentication failed:[/bold red] {exc}")
        raise typer.Exit(code=2)
    except Exception as exc:
        handle_cli_exception(exc, context="SSH login", endpoint="/auth/ssh/verify", default_exit_code=2)


def _format_retry_duration(seconds: Optional[int]) -> Optional[str]:
    if not seconds or seconds <= 0:
        return None
    mins, secs = divmod(int(seconds), 60)
    if mins and secs:
        return f"{mins}m {secs}s"
    if mins:
        return f"{mins} minute" if mins == 1 else f"{mins} minutes"
    return f"{secs} second" if secs == 1 else f"{secs} seconds"


def _print_password_auth_error(exc: auth_providers_mod.PasswordAuthError) -> None:
    """Print clear, structured, actionable diagnostics for Local Credential errors without leaking secrets."""
    code = exc.code or "LOCAL_AUTH_ERROR"

    if isinstance(exc, auth_providers_mod.InvalidCredentialsError):
        console.print(f"[bold red]✗ Login failed [{code}]: Invalid username/email or password.[/bold red]")
        console.print("[dim]Cause: The supplied username/email and password did not match an active Local Credential.[/dim]")
        console.print("[yellow]Fix: Double-check your credentials, or reset your password on FlairHub.[/yellow]")
        return

    if isinstance(exc, auth_providers_mod.EmailNotVerifiedError):
        console.print(f"[bold red]✗ Login failed [{code}]: Email address is not verified.[/bold red]")
        console.print("[dim]Cause: FlairHub requires email verification before signing in with a Local Credential.[/dim]")
        console.print("[yellow]Fix: Click the verification link sent to your email (or request a new one on FlairHub), then re-run 'flair auth login --username <user>'.[/yellow]")
        return

    if isinstance(exc, auth_providers_mod.AccountLockedError):
        wait_str = _format_retry_duration(exc.retry_after_seconds)
        wait_note = f" Try again in {wait_str}." if wait_str else ""
        console.print(f"[bold red]✗ Login failed [{code}]: Account temporarily locked.[/bold red]")
        console.print(f"[dim]Cause: Too many consecutive failed sign-in attempts.{wait_note}[/dim]")
        fix_wait = f"Wait {wait_str} before retrying" if wait_str else "Wait for the lockout window to expire"
        console.print(f"[yellow]Fix: {fix_wait}, or reset your password on FlairHub to unlock immediately.[/yellow]")
        return

    if isinstance(exc, auth_providers_mod.RateLimitedError):
        wait_str = _format_retry_duration(exc.retry_after_seconds)
        wait_note = f" Retry after {wait_str}." if wait_str else ""
        console.print(f"[bold red]✗ Authentication throttled [{code}]: Too many requests.[/bold red]")
        console.print(f"[dim]Cause: {exc}{wait_note}[/dim]")
        console.print("[yellow]Fix: Wait a moment before retrying.[/yellow]")
        return

    if isinstance(exc, auth_providers_mod.RefreshTokenRevokedError):
        if exc.reused:
            console.print(f"[bold red]✗ Session revoked [{code}]: Refresh token reuse detected.[/bold red]")
            console.print("[dim]Cause: A previously rotated Refresh Token was presented again, so FlairHub revoked the entire session family for security.[/dim]")
            console.print("[yellow]Fix: Run 'flair auth login --username <user>' to establish a new session and review your FlairHub account security.[/yellow]")
        else:
            console.print(f"[bold red]✗ Session expired [{code}]: Refresh token is no longer valid.[/bold red]")
            console.print(f"[dim]Cause: {exc}[/dim]")
            console.print("[yellow]Fix: Run 'flair auth login --username <user>' to sign in again.[/yellow]")
        return

    console.print(f"[bold red]✗ Login failed [{code}]: {exc}[/bold red]")
    console.print("[yellow]Fix: Check your username/email and password and try again.[/yellow]")


def _format_session_identity(s: session_mod.Session) -> str:
    principal = s.principal or s.wallet_address or "unknown"
    if s.username:
        email_part = f", {s.email}" if s.email else ""
        return f"{s.username} ({principal}{email_part})"
    return principal


def _password_login(
    username: Optional[str],
    password: Optional[str],
    password_stdin: bool,
    force: bool,
):
    """Authenticate directly in the terminal via Local Credential (username/email + password)."""
    if password is not None and password_stdin:
        console.print("[bold red]✗ Error [CONFLICTING_PASSWORD_INPUT]: Cannot combine --password and --password-stdin.[/bold red]")
        raise typer.Exit(code=1)

    if not force:
        existing_session = session_mod.load_session(auto_renew=False)
        if existing_session:
            console.print("✓ [bold green]You are already logged in[/bold green]")
            console.print(f"Identity: [bold]{_format_session_identity(existing_session)}[/bold]")
            console.print(f"Auth method: [dim]{existing_session.auth_method}[/dim]")
            console.print(f"Session expires at: {existing_session.expires_at}")
            console.print("[dim]Use --force to re-authenticate[/dim]")
            return

    identifier = (username or "").strip()
    if not identifier:
        if password_stdin:
            console.print("[bold red]✗ Error [USERNAME_REQUIRED]: --username (-u) is required when using --password-stdin.[/bold red]")
            raise typer.Exit(code=1)
        identifier = typer.prompt("Username or email").strip()
        if not identifier:
            console.print("[bold red]✗ Error [CREDENTIALS_REQUIRED]: Username or email cannot be empty.[/bold red]")
            raise typer.Exit(code=1)

    secret_password = password
    if password_stdin:
        secret_password = sys.stdin.read().rstrip("\r\n")
        if not secret_password:
            console.print("[bold red]✗ Error [CREDENTIALS_REQUIRED]: No password received on stdin.[/bold red]")
            raise typer.Exit(code=1)
    elif secret_password is None:
        secret_password = typer.prompt("Password", hide_input=True)
        if not secret_password:
            console.print("[bold red]✗ Error [CREDENTIALS_REQUIRED]: Password cannot be empty.[/bold red]")
            raise typer.Exit(code=1)

    try:
        s = auth_providers_mod.authenticate_with_password(
            identifier=identifier,
            password=secret_password,
            save=True,
        )
        console.print("✓ [bold green]Login successful (Local Credential auto-refresh enabled)[/bold green]")
        if s.username:
            email_suffix = f" ({s.email})" if s.email else ""
            console.print(f"User: [bold]{s.username}[/bold]{email_suffix}")
        console.print(f"Principal: [bold]{s.principal or s.wallet_address}[/bold]")
        console.print(f"Auth method: [dim]password (auto-refresh)[/dim]")
        console.print(f"Access token expires at: [dim]{s.expires_at} (auto-refreshes transparently)[/dim]")
        if s.refresh_expires_at:
            console.print(f"Refresh session expires at: [dim]{s.refresh_expires_at}[/dim]")
        return
    except auth_providers_mod.PasswordAuthError as exc:
        _print_password_auth_error(exc)
        raise typer.Exit(code=2)
    except Exception as exc:
        handle_cli_exception(exc, context="Local Credential login", endpoint="/auth/signin/password", default_exit_code=2)


@app.command("login")
def login(
    auth_url: Optional[str] = typer.Option(None, "--auth-url", help="Shared authentication frontend URL (browser login)"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Print the login URL instead of opening a browser"),
    force: bool = typer.Option(False, "--force", help="Force re-authentication even if a valid session exists"),
    ssh: bool = typer.Option(False, "--ssh", help="Authenticate via local Flair SSH Auth Key challenge-response"),
    browser: bool = typer.Option(False, "--browser", help="Authenticate via FlairHub browser sign-in (OAuth, Wallet, or Local Credential)"),
    key_path: Optional[str] = typer.Option(None, "--key-path", help="Explicit SSH private key path (implies --ssh)"),
    local: bool = typer.Option(False, "--local", help="Authenticate in the terminal with Local Credential (prompts for username/email and password)"),
    username: Optional[str] = typer.Option(None, "--username", "-u", help="Username or email for Local Credential login (prompts securely if --password is omitted)"),
    password: Optional[str] = typer.Option(None, "--password", "-p", help="Password for Local Credential login (prefer omitting to prompt securely or use --password-stdin)"),
    password_stdin: bool = typer.Option(False, "--password-stdin", help="Read Local Credential password from stdin (safe for scripts/CI)"),
):
    """Authenticate with FlairHub via Browser, SSH Key, or Local Credential.

    Pathways:
      - flair auth login                              Open FlairHub browser sign-in (OAuth, Wallet, or Local)
      - flair auth login --ssh [--key-path <path>]    Authenticate via registered SSH Auth Key
      - flair auth login --username <user>            Authenticate via Local Credential (masked password prompt)
      - flair auth login -u <user> -p <password>      Direct Local Credential login (or use --password-stdin)
      - flair auth login --local                      Interactive Local Credential login (prompts for both)
    """
    wants_ssh = ssh or bool(key_path)
    wants_local = local or (username is not None) or (password is not None) or password_stdin
    wants_browser = browser or no_browser or bool(auth_url)

    selected_count = sum([wants_ssh, wants_local, wants_browser])
    if selected_count > 1:
        console.print(
            "[bold red]✗ Error [CONFLICTING_AUTH_OPTIONS]: Choose only one authentication pathway "
            "(--browser, --ssh, or --username/--password/--local).[/bold red]"
        )
        raise typer.Exit(code=1)

    if wants_ssh:
        return _ssh_login(key_path=key_path, force=force, fallback_to_browser=False)

    if wants_local:
        return _password_login(
            username=username,
            password=password,
            password_stdin=password_stdin,
            force=force,
        )

    return _browser_login(auth_url=auth_url, open_browser=not no_browser, force=force)


@app.command("status")
def status(
    offline: bool = typer.Option(
        False,
        "--offline",
        help="Skip live backend verification and inspect only the local session token",
    ),
):
    """Show auth status, verifying live against the backend unless --offline is set."""
    had_session_file = session_mod.has_stored_session_file()
    raw_session = session_mod.load_session_raw()
    if raw_session is None:
        if had_session_file:
            session_mod.clear_session()
            console.print(
                "Not logged in (session expired — run 'flair auth login')",
                style="red",
            )
            raise typer.Exit(code=2)
        console.print("Not logged in", style="yellow")
        raise typer.Exit(code=0)

    is_ssh = raw_session.auth_method == "ssh"
    is_password = raw_session.auth_method == "password"
    if is_ssh:
        method_label = "ssh (auto-renew)"
    elif is_password:
        method_label = "password (auto-refresh)"
    else:
        method_label = raw_session.auth_method

    if offline:
        s = session_mod.load_session(auto_renew=False)
        if not s:
            if is_ssh:
                identity_label = _format_session_identity(raw_session)
                fp_note = f", key: {raw_session.ssh_fingerprint}" if raw_session.ssh_fingerprint else ""
                console.print(
                    f"Logged in as [bold]{identity_label}[/bold] via {method_label}{fp_note} "
                    f"(cached token expired: {raw_session.expires_at}; will auto-renew online) "
                    "[yellow](offline check only)[/yellow]",
                    style="green",
                )
                return
            if is_password and session_mod.is_refresh_token_valid(raw_session):
                identity_label = _format_session_identity(raw_session)
                refresh_note = (
                    f"; refresh valid until: {raw_session.refresh_expires_at}"
                    if raw_session.refresh_expires_at
                    else ""
                )
                console.print(
                    f"Logged in as [bold]{identity_label}[/bold] via {method_label} "
                    f"(cached access token expired: {raw_session.expires_at}{refresh_note}; will auto-refresh online) "
                    "[yellow](offline check only)[/yellow]",
                    style="green",
                )
                return
            console.print(
                "Not logged in (session expired — run 'flair auth login')",
                style="red",
            )
            raise typer.Exit(code=2)

        identity_label = _format_session_identity(s)
        fp_note = f", key: {s.ssh_fingerprint}" if s.ssh_fingerprint else ""
        refresh_note = (
            f", refresh expires: {s.refresh_expires_at}"
            if is_password and s.refresh_expires_at
            else ""
        )
        console.print(
            f"Logged in as [bold]{identity_label}[/bold] via {method_label}{fp_note} "
            f"(expires: {s.expires_at}{refresh_note}) [yellow](offline check only)[/yellow]",
            style="green",
        )
        return

    # Online check: handle password refresh errors explicitly so REFRESH_TOKEN_REUSED is surfaced clearly
    s = session_mod.load_session(auto_renew=False)
    if s is None and is_password:
        if not session_mod.is_refresh_token_valid(raw_session):
            session_mod.clear_session()
            console.print(
                "Not logged in (refresh session expired — run 'flair auth login --username <user>')",
                style="red",
            )
            raise typer.Exit(code=2)
        try:
            s = auth_providers_mod.refresh_password_session(raw_session, save=True)
        except auth_providers_mod.RefreshTokenRevokedError as exc:
            session_mod.clear_session()
            _print_password_auth_error(exc)
            raise typer.Exit(code=2)
        except (httpx.RequestError, httpx.TimeoutException):
            identity_label = _format_session_identity(raw_session)
            console.print(
                f"Logged in as [bold]{identity_label}[/bold] via {method_label} "
                f"(cached access token expired: {raw_session.expires_at}) "
                "[yellow](offline — could not auto-refresh with backend)[/yellow]",
                style="green",
            )
            return
        except Exception:
            identity_label = _format_session_identity(raw_session)
            console.print(
                f"Logged in as [bold]{identity_label}[/bold] via {method_label} "
                f"(cached access token expired: {raw_session.expires_at}) "
                "[yellow](offline — could not auto-refresh with backend)[/yellow]",
                style="green",
            )
            return
    elif s is None:
        s = session_mod.load_session(auto_renew=True)

    if not s:
        if is_ssh and session_mod.has_stored_session_file():
            # SSH binding preserved (e.g. offline/network or passphrase unavailable during renewal)
            identity_label = _format_session_identity(raw_session)
            console.print(
                f"Logged in as [bold]{identity_label}[/bold] via {method_label} "
                f"(cached token expired: {raw_session.expires_at}) "
                "[yellow](offline — could not auto-renew with backend)[/yellow]",
                style="green",
            )
            return
        console.print(
            "Not logged in (session expired — run 'flair auth login')",
            style="red",
        )
        raise typer.Exit(code=2)

    identity_label = _format_session_identity(s)
    fp_note = f", key: {s.ssh_fingerprint}" if s.ssh_fingerprint else ""
    refresh_note = (
        f", refresh expires: {s.refresh_expires_at}"
        if is_password and s.refresh_expires_at
        else ""
    )

    try:
        with _client_with_auth() as client:
            resp = client.get("/auth/identities", timeout=5.0)
        if resp.status_code == 401:
            session_mod.clear_session()
            console.print(
                "Not logged in (session expired or rejected by backend — run 'flair auth login')",
                style="red",
            )
            raise typer.Exit(code=2)
        if 200 <= resp.status_code < 300:
            # Reload in case FlairAutoRenewAuth silently renewed during the request
            refreshed = session_mod.load_session(auto_renew=False) or s
            refreshed_identity = _format_session_identity(refreshed)
            refreshed_note = (
                f", refresh expires: {refreshed.refresh_expires_at}"
                if is_password and refreshed.refresh_expires_at
                else ""
            )
            console.print(
                f"Logged in as [bold]{refreshed_identity}[/bold] "
                f"via {method_label}{fp_note} (expires: {refreshed.expires_at}{refreshed_note}, verified with backend)",
                style="green",
            )
            return
        # Non-401 server errors (e.g. 5xx wake-up/outage): keep valid local session and warn
        console.print(
            f"Logged in as [bold]{identity_label}[/bold] via {method_label}{fp_note} "
            f"(expires: {s.expires_at}{refresh_note}) "
            f"[yellow](offline — backend returned HTTP {resp.status_code})[/yellow]",
            style="green",
        )
    except typer.Exit:
        raise
    except (httpx.RequestError, httpx.TimeoutException):
        console.print(
            f"Logged in as [bold]{identity_label}[/bold] via {method_label}{fp_note} "
            f"(expires: {s.expires_at}{refresh_note}) "
            "[yellow](offline — could not verify with backend)[/yellow]",
            style="green",
        )


@app.command("logout")
def logout():
    """Logout this device and clear local session (revokes only this machine's Refresh Token family)."""
    raw_session = session_mod.load_session_raw()
    revoked_server = True
    had_password_refresh = bool(
        raw_session and raw_session.auth_method == "password" and raw_session.refresh_token
    )
    if had_password_refresh and raw_session and raw_session.refresh_token:
        revoked_server = auth_providers_mod.revoke_password_session(
            raw_session.refresh_token,
            timeout=5.0,
        )

    session_mod.clear_session()

    if had_password_refresh and not revoked_server:
        console.print(
            "Local session cleared [yellow](warning: could not reach FlairHub to revoke this device's refresh token)[/yellow]",
            style="green",
        )
        return
    if had_password_refresh:
        console.print("Logged out, device refresh session revoked, and local session cleared", style="green")
        return
    console.print("Logged out and session cleared", style="green")