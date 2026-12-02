"""
Auth commands (browser provider selection plus SSH key setup helpers).

Design: The CLI starts a temporary local HTTP callback server, opens the browser with the
auth URL + cli_redirect parameter. The frontend signs the user in, then redirects back to
the CLI's callback URL with the session token. The CLI captures the token and saves it.

Session tokens are cached in ~/.flair/session.json. Embedded token expiration (JWT `exp`
claim or `universal` wallet `Expiration Time`) is the single source of truth for Auth Session
validity; configured `session_timeout_minutes` (default 30 min) is strictly a fallback for
opaque tokens without an embedded expiration.
"""
from __future__ import annotations
from typing import Optional
import html as html_mod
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
    if key_path_override:
        return Path(key_path_override).expanduser()

    return ssh_mod.default_ssh_key_path()


@ssh_app.command("setup")
def ssh_setup(
    key_path: str = typer.Option(None, "--key-path", help="SSH private key path to create or reuse"),
    passphrase: str = typer.Option(None, "--passphrase", help="Optional passphrase to encrypt the SSH key", hide_input=True),
    no_passphrase: bool = typer.Option(False, "--no-passphrase", help="Generate an unencrypted SSH key"),
    overwrite: bool = typer.Option(False, "--overwrite", help="Overwrite an existing SSH key at the target path"),
):
    """Generate or register the SSH key used for Flair commit signing.

    By default this creates a dedicated Flair key at ~/.ssh/id_ed25519_flair and
    registers the public key with the Flair backend.
    """
    resolved_key_path = _resolve_ssh_key_path(key_path)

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
                json={"publicKey": metadata.public_key},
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
    console.print(f"[dim]Flair principal:[/dim] {metadata.principal}")
    if registered_key.get("fingerprint"):
        console.print(f"[dim]Backend fingerprint:[/dim] {registered_key.get('fingerprint')}")
    console.print("[dim]Next:[/dim] run flair auth ssh env to get ssh-agent activation instructions.")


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
    """HTTP handler for the OAuth2 callback endpoint."""
    
    # Class variables to store the received token
    token = None
    principal = None
    wallet = None
    error = None
    
    def do_GET(self):
        """Handle the redirect from the auth frontend."""
        parsed = urlparse(self.path)
        query_params = parse_qs(parsed.query)
        
        # Google returns sessionToken/principal; wallet auth returns token/wallet.
        token_list = query_params.get('sessionToken', []) or query_params.get('token', [])
        principal_list = query_params.get('principal', [])
        wallet_list = query_params.get('wallet', [])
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
            self._send_response(
                "Authentication successful",
                "You are signed in to Flair. You can close this window and return to your terminal.",
            )
        else:
            CallbackHandler.error = "Missing token or wallet in callback"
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
                    expires_at=expires_at_str
                )
                session_mod.save_session(s)
                console.print("✓ [bold green]Login successful[/bold green]")
                console.print(f"Principal: [bold]{CallbackHandler.principal}[/bold]")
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


@app.command("login")
def login(
    auth_url: str = typer.Option(None, "--auth-url", help="Shared authentication frontend URL"),
    no_browser: bool = typer.Option(False, "--no-browser", help="Print the login URL instead of opening a browser"),
    force: bool = typer.Option(False, "--force", help="Force re-authentication even if valid session exists"),
):
    """Open the shared sign-in page and let the user choose an authentication provider."""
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
    s = session_mod.load_session()
    if not s:
        if had_session_file:
            console.print(
                "Not logged in (session expired — run 'flair auth login')",
                style="red",
            )
            raise typer.Exit(code=2)
        console.print("Not logged in", style="yellow")
        raise typer.Exit(code=0)

    principal = s.principal or s.wallet_address
    if offline:
        console.print(
            f"Logged in as [bold]{principal}[/bold] (expires: {s.expires_at}) [yellow](offline check only)[/yellow]",
            style="green",
        )
        return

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
            console.print(
                f"Logged in as [bold]{principal}[/bold] (expires: {s.expires_at}, verified with backend)",
                style="green",
            )
            return
        # Non-401 server errors (e.g. 5xx wake-up/outage): keep valid local session and warn
        console.print(
            f"Logged in as [bold]{principal}[/bold] (expires: {s.expires_at}) "
            f"[yellow](offline — backend returned HTTP {resp.status_code})[/yellow]",
            style="green",
        )
    except typer.Exit:
        raise
    except (httpx.RequestError, httpx.TimeoutException):
        console.print(
            f"Logged in as [bold]{principal}[/bold] (expires: {s.expires_at}) "
            "[yellow](offline — could not verify with backend)[/yellow]",
            style="green",
        )


@app.command("logout")
def logout():
    """Logout and clear local session token."""
    session_mod.clear_session()
    console.print("Logged out and session cleared", style="green")