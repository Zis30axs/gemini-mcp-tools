#!/usr/bin/env python3
"""Single-file MCP server (Streamable HTTP) with OAuth 2.0 + DCR.

Standard library only. Tools: shell_exec, read_file, write_file,
list_dir, fetch_url. File tools are confined to WORKSPACE; shell runs
with cwd=WORKSPACE.

Env:
  PORT          listen port (default 8000)
  WORKSPACE     workspace dir (default /workspace)
  BASE_URL      public base URL, e.g. https://su30mk2.anthr0p1c.xyz
  MCP_PASSWORD  password for the OAuth authorize page (required)
"""

import base64
import hashlib
import hmac
import html
import json
import os
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("PORT", "8000"))
WORKSPACE = Path(os.environ.get("WORKSPACE", "/workspace")).resolve()
BASE_URL = os.environ.get("BASE_URL", f"http://127.0.0.1:{PORT}").rstrip("/")
MCP_PASSWORD = os.environ.get("MCP_PASSWORD", "")
STATE_FILE = WORKSPACE / ".mcp_state.json"
MAX_BODY = 5 * 1024 * 1024
MAX_OUTPUT = 20000
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
TOKEN_TTL = 24 * 3600
REFRESH_TTL = 90 * 24 * 3600
CODE_TTL = 600

_lock = threading.Lock()


# ---------------------------------------------------------------- state
def load_state():
    try:
        data = json.loads(STATE_FILE.read_text())
        if isinstance(data, dict):
            for key in ("clients", "codes", "tokens", "refresh_tokens"):
                data.setdefault(key, {})
            return data
    except Exception:
        pass
    return {"clients": {}, "codes": {}, "tokens": {}, "refresh_tokens": {}}


def save_state(state):
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.replace(STATE_FILE)


def prune(state):
    now = time.time()
    for section in ("codes", "tokens", "refresh_tokens"):
        state[section] = {
            k: v for k, v in state[section].items() if v.get("expires", 0) > now
        }


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


# ---------------------------------------------------------------- tools
TOOLS = [
    {
        "name": "shell_exec",
        "description": "Run a shell command in the workspace and return stdout, stderr and exit code.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run."},
                "timeout": {
                    "type": "integer",
                    "description": "Timeout in seconds (default 60, max 300).",
                },
            },
            "required": ["command"],
        },
    },
    {
        "name": "read_file",
        "description": "Read a text file inside the workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
    {
        "name": "write_file",
        "description": "Write a text file inside the workspace, creating parent directories.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
            },
            "required": ["path", "content"],
        },
    },
    {
        "name": "list_dir",
        "description": "List a directory inside the workspace.",
        "inputSchema": {
            "type": "object",
            "properties": {"path": {"type": "string", "description": "Default '.'"}},
        },
    },
    {
        "name": "fetch_url",
        "description": "Fetch an http(s) URL and return the status code and body text (truncated).",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string"}},
            "required": ["url"],
        },
    },
]


def truncate(text, limit=MAX_OUTPUT):
    if len(text) > limit:
        return text[:limit] + f"\n... [truncated, {len(text)} chars total]"
    return text


def safe_path(path):
    p = Path(path)
    target = p.resolve() if p.is_absolute() else (WORKSPACE / p).resolve()
    if target != WORKSPACE and WORKSPACE not in target.parents:
        raise ValueError(f"path escapes workspace: {path}")
    return target


def tool_shell_exec(args):
    command = args["command"]
    timeout = max(1, min(int(args.get("timeout", 60)), 300))
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            command,
            shell=True,
            cwd=str(WORKSPACE),
            capture_output=True,
            text=True,
            errors="replace",
            timeout=timeout,
        )
        return (
            f"exit_code: {proc.returncode}\n"
            f"--- stdout ---\n{truncate(proc.stdout)}\n"
            f"--- stderr ---\n{truncate(proc.stderr)}"
        ), proc.returncode != 0
    except subprocess.TimeoutExpired as e:
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
        return (
            f"timed out after {timeout}s\n--- stdout ---\n{truncate(out)}\n"
            f"--- stderr ---\n{truncate(err)}"
        ), True


def tool_read_file(args):
    target = safe_path(args["path"])
    if not target.is_file():
        raise ValueError(f"not a file: {args['path']}")
    return truncate(target.read_text(errors="replace"), 50000), False


def tool_write_file(args):
    target = safe_path(args["path"])
    target.parent.mkdir(parents=True, exist_ok=True)
    content = args["content"]
    target.write_text(content)
    return f"wrote {len(content.encode())} bytes to {target.relative_to(WORKSPACE)}", False


def tool_list_dir(args):
    target = safe_path(args.get("path", "."))
    if not target.is_dir():
        raise ValueError(f"not a directory: {args.get('path', '.')}")
    lines = []
    for entry in sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name)):
        kind = "dir " if entry.is_dir() else "file"
        size = "" if entry.is_dir() else f" {entry.stat().st_size}B"
        lines.append(f"{kind} {entry.name}{size}")
    return "\n".join(lines) or "(empty)", False


def tool_fetch_url(args):
    url = args["url"]
    if urllib.parse.urlparse(url).scheme not in ("http", "https"):
        raise ValueError("only http/https URLs are allowed")
    req = urllib.request.Request(url, headers={"User-Agent": "su30mk2-mcp/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = resp.read(512 * 1024)
            status = resp.status
            charset = resp.headers.get_content_charset() or "utf-8"
    except urllib.error.HTTPError as e:
        body = e.read(512 * 1024)
        status = e.code
        charset = e.headers.get_content_charset() or "utf-8" if e.headers else "utf-8"
    return f"status: {status}\n--- body ---\n{truncate(body.decode(charset, errors='replace'))}", False


TOOL_FUNCS = {
    "shell_exec": tool_shell_exec,
    "read_file": tool_read_file,
    "write_file": tool_write_file,
    "list_dir": tool_list_dir,
    "fetch_url": tool_fetch_url,
}


def call_tool(name, args):
    func = TOOL_FUNCS.get(name)
    if func is None:
        return {"content": [{"type": "text", "text": f"unknown tool: {name}"}], "isError": True}
    try:
        text, is_error = func(args or {})
    except Exception as e:
        text, is_error = f"error: {e}", True
    return {"content": [{"type": "text", "text": text}], "isError": is_error}


# ---------------------------------------------------------------- handler
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "su30mk2-mcp/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")

    # -- helpers
    def send_json(self, obj, status=200, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_html(self, page, status=200):
        body = page.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("request body too large")
        return self.rfile.read(length) if length else b""

    def read_json(self):
        raw = self.read_body()
        return json.loads(raw) if raw else {}

    def read_form(self):
        raw = self.read_body().decode(errors="replace")
        if raw.lstrip().startswith("{"):
            return {k: str(v) for k, v in json.loads(raw).items()}
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    # -- routing
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        if path == "/":
            return self.send_json({"ok": True, "service": "su30mk2-mcp", "mcp": f"{BASE_URL}/mcp"})
        if path == "/.well-known/oauth-protected-resource":
            return self.send_json({
                "resource": f"{BASE_URL}/mcp",
                "authorization_servers": [BASE_URL],
                "bearer_methods_supported": ["header"],
                "scopes_supported": ["mcp"],
            })
        if path == "/.well-known/oauth-authorization-server":
            return self.send_json({
                "issuer": BASE_URL,
                "authorization_endpoint": f"{BASE_URL}/oauth/authorize",
                "token_endpoint": f"{BASE_URL}/oauth/token",
                "registration_endpoint": f"{BASE_URL}/oauth/register",
                "response_types_supported": ["code"],
                "grant_types_supported": ["authorization_code", "refresh_token"],
                "code_challenge_methods_supported": ["S256"],
                "token_endpoint_auth_methods_supported": ["none"],
                "scopes_supported": ["mcp"],
            })
        if path == "/oauth/authorize":
            params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
            return self.authorize_page(params)
        if path == "/mcp":
            return self.send_json(
                {"error": "method_not_allowed", "detail": "SSE not supported, use POST"},
                status=405, headers={"Allow": "POST"},
            )
        return self.send_json({"error": "not_found"}, status=404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
        try:
            if path == "/oauth/register":
                return self.oauth_register()
            if path == "/oauth/authorize":
                return self.oauth_authorize_submit()
            if path == "/oauth/token":
                return self.oauth_token()
            if path == "/mcp":
                return self.mcp_post()
        except ValueError as e:
            return self.send_json({"error": "invalid_request", "detail": str(e)}, status=400)
        except Exception as e:
            return self.send_json({"error": "server_error", "detail": str(e)}, status=500)
        return self.send_json({"error": "not_found"}, status=404)

    # -- OAuth
    def oauth_register(self):
        data = self.read_json()
        redirect_uris = data.get("redirect_uris") or []
        if not redirect_uris:
            return self.send_json(
                {"error": "invalid_client_metadata", "detail": "redirect_uris required"},
                status=400,
            )
        client_id = secrets.token_urlsafe(24)
        with _lock:
            state = load_state()
            prune(state)
            state["clients"][client_id] = {
                "redirect_uris": redirect_uris,
                "client_name": data.get("client_name", ""),
                "created": int(time.time()),
            }
            save_state(state)
        return self.send_json({
            "client_id": client_id,
            "client_id_issued_at": int(time.time()),
            "redirect_uris": redirect_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "client_name": data.get("client_name", ""),
        }, status=201)

    def authorize_page(self, params, error=""):
        if not MCP_PASSWORD:
            return self.send_html("<h1>MCP_PASSWORD is not set on the server</h1>", status=500)
        hidden = "".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}">'
            for k, v in params.items()
        )
        err = f'<p style="color:#c00">{html.escape(error)}</p>' if error else ""
        page = f"""<!DOCTYPE html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>su30mk2 MCP sign in</title></head>
<body style="font-family:sans-serif;max-width:360px;margin:10vh auto;padding:0 16px">
<h2>su30mk2 MCP</h2><p>Enter the server password to authorize this client.</p>{err}
<form method="POST" action="/oauth/authorize">{hidden}
<input type="password" name="password" autofocus autocomplete="current-password"
 style="width:100%;padding:10px;margin:8px 0;box-sizing:border-box">
<button type="submit" style="width:100%;padding:10px">Authorize</button>
</form></body></html>"""
        return self.send_html(page)

    def oauth_authorize_submit(self):
        form = self.read_form()
        if not MCP_PASSWORD:
            return self.send_html("<h1>MCP_PASSWORD is not set on the server</h1>", status=500)
        params = {k: v for k, v in form.items() if k != "password"}
        if not hmac.compare_digest(form.get("password", ""), MCP_PASSWORD):
            return self.authorize_page(params, error="Wrong password.")
        client_id = form.get("client_id", "")
        redirect_uri = form.get("redirect_uri", "")
        with _lock:
            state = load_state()
            prune(state)
            client = state["clients"].get(client_id)
            if client is None:
                return self.authorize_page(params, error="Unknown client. Register first.")
            if redirect_uri not in client["redirect_uris"]:
                return self.authorize_page(params, error="redirect_uri not registered for this client.")
            code = secrets.token_urlsafe(32)
            state["codes"][token_hash(code)] = {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "code_challenge": form.get("code_challenge", ""),
                "scope": form.get("scope", "mcp"),
                "expires": time.time() + CODE_TTL,
            }
            save_state(state)
        query = {"code": code}
        if form.get("state"):
            query["state"] = form["state"]
        sep = "&" if "?" in redirect_uri else "?"
        location = redirect_uri + sep + urllib.parse.urlencode(query)
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def issue_tokens(self, state, client_id, scope):
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        now = time.time()
        state["tokens"][token_hash(access)] = {
            "client_id": client_id, "scope": scope, "expires": now + TOKEN_TTL,
        }
        state["refresh_tokens"][token_hash(refresh)] = {
            "client_id": client_id, "scope": scope, "expires": now + REFRESH_TTL,
        }
        return {
            "access_token": access,
            "token_type": "Bearer",
            "expires_in": TOKEN_TTL,
            "refresh_token": refresh,
            "scope": scope,
        }

    def oauth_token(self):
        form = self.read_form()
        grant = form.get("grant_type", "")
        with _lock:
            state = load_state()
            prune(state)
            if grant == "authorization_code":
                entry = state["codes"].pop(token_hash(form.get("code", "")), None)
                if entry is None:
                    save_state(state)
                    return self.send_json({"error": "invalid_grant"}, status=400)
                if form.get("redirect_uri") and form["redirect_uri"] != entry["redirect_uri"]:
                    save_state(state)
                    return self.send_json({"error": "invalid_grant", "detail": "redirect_uri mismatch"}, status=400)
                challenge = entry.get("code_challenge", "")
                if challenge:
                    verifier = form.get("code_verifier", "")
                    digest = base64.urlsafe_b64encode(
                        hashlib.sha256(verifier.encode()).digest()
                    ).rstrip(b"=").decode()
                    if not hmac.compare_digest(digest, challenge):
                        save_state(state)
                        return self.send_json({"error": "invalid_grant", "detail": "PKCE verification failed"}, status=400)
                result = self.issue_tokens(state, entry["client_id"], entry.get("scope", "mcp"))
                save_state(state)
                return self.send_json(result)
            if grant == "refresh_token":
                entry = state["refresh_tokens"].pop(token_hash(form.get("refresh_token", "")), None)
                if entry is None:
                    save_state(state)
                    return self.send_json({"error": "invalid_grant"}, status=400)
                result = self.issue_tokens(state, entry["client_id"], entry.get("scope", "mcp"))
                save_state(state)
                return self.send_json(result)
            return self.send_json({"error": "unsupported_grant_type"}, status=400)

    def check_bearer(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        with _lock:
            state = load_state()
            prune(state)
            return token_hash(auth[7:].strip()) in state["tokens"]

    # -- MCP
    def mcp_post(self):
        if not self.check_bearer():
            return self.send_json(
                {"error": "unauthorized"},
                status=401,
                headers={
                    "WWW-Authenticate": (
                        f'Bearer resource_metadata="{BASE_URL}/.well-known/oauth-protected-resource"'
                    )
                },
            )
        payload = self.read_json()
        if isinstance(payload, list):
            responses = [r for r in (self.handle_rpc(item) for item in payload) if r is not None]
            if not responses:
                return self.send_empty(202)
            return self.send_json(responses)
        response = self.handle_rpc(payload)
        if response is None:
            return self.send_empty(202)
        return self.send_json(response)

    def send_empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def handle_rpc(self, msg):
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None,
                    "error": {"code": -32600, "message": "invalid request"}}
        method = msg.get("method", "")
        msg_id = msg.get("id")
        params = msg.get("params") or {}
        if method.startswith("notifications/"):
            return None
        if method == "initialize":
            requested = params.get("protocolVersion", "")
            version = requested if requested in SUPPORTED_PROTOCOLS else "2025-03-26"
            result = {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "su30mk2-mcp", "version": "1.0.0"},
                "instructions": "Shell, file and web-fetch tools on a small personal server. "
                                "Files are confined to the workspace; shell runs there too.",
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            result = call_tool(params.get("name", ""), params.get("arguments") or {})
        else:
            return {"jsonrpc": "2.0", "id": msg_id,
                    "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}


def main():
    WORKSPACE.mkdir(parents=True, exist_ok=True)
    if not MCP_PASSWORD:
        sys.stderr.write("WARNING: MCP_PASSWORD not set, authorize page disabled\n")
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    sys.stderr.write(f"su30mk2-mcp listening on 0.0.0.0:{PORT}, base={BASE_URL}, workspace={WORKSPACE}\n")
    server.serve_forever()


if __name__ == "__main__":
    main()
