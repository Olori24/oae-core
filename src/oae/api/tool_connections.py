"""Connected tools: governed MCP-client + built-in connectors.

A tenant connects a tool source once (an external MCP server over
Streamable HTTP, GitHub, a generic HTTP/API base, or the web), OAE
discovers its tools, and calls run under governance:

- credentials are stored encrypted (encrypt-then-MAC, key derived from
  the server secret + tenant) and never returned by any endpoint;
- outbound URLs are SSRF-guarded (https only outside dev, private /
  loopback / link-local targets refused, redirects re-validated,
  timeouts and response-size caps);
- read tools execute immediately for requester roles; write tools
  (explicit built-in classification, MCP ``readOnlyHint`` absent/false,
  or write-shaped names) create a pending approval that an approver
  must approve before anything executes -- self-approval is refused
  unless the approver is the tenant owner, and that is recorded;
- every connect / test / call / approval decision writes an audit
  event with principal, tool, and outcome (arguments are hashed, not
  stored, so secrets in arguments do not land in the audit log).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import threading
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote, urlencode, urljoin, urlparse
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import (
    TenantPrincipal,
    require_approver_principal,
    require_principal,
    require_requester_principal,
)
from oae.api.config import settings
from oae.api.db import db

router = APIRouter(tags=["tool-connections"])
logger = logging.getLogger(__name__)

KINDS = ("mcp_http", "github", "vercel", "http_api", "web")
MAX_RESPONSE_BYTES = 512 * 1024
HTTP_TIMEOUT_SECONDS = 20.0
_WRITE_NAME = re.compile(
    r"(create|update|delete|remove|write|send|post|put|patch|merge|push|"
    r"deploy|publish|invite|revoke|approve|execute|run_|set_|add_|edit)",
    re.IGNORECASE,
)

CATALOG: list[dict[str, Any]] = [
    {
        "kind": "mcp_http",
        "name": "External MCP server",
        "description": "Connect any Streamable HTTP MCP server; OAE discovers and governs its tools.",
        "needs_url": True,
        "needs_credential": False,
    },
    {
        "kind": "github",
        "name": "GitHub",
        "description": "Read public repositories/issues with no token; add a token for private repos. Creating issues needs approval.",
        "needs_url": False,
        "needs_credential": False,
        "credential_hint": "Optional: GitHub personal access token (github.com/settings/tokens) for private repositories.",
    },
    {
        "kind": "vercel",
        "name": "Vercel",
        "description": "Read projects/deployments; creating deployments needs approval.",
        "needs_url": False,
        "needs_credential": True,
        "credential_hint": "Vercel API token from vercel.com/account/tokens — validated on connect, stored encrypted.",
    },
    {
        "kind": "http_api",
        "name": "HTTP / API",
        "description": "Call a REST API under a base URL; non-GET requests need approval.",
        "needs_url": True,
        "needs_credential": False,
    },
    {
        "kind": "web",
        "name": "Web fetch & search",
        "description": "Fetch public pages and search the web (read-only).",
        "needs_url": False,
        "needs_credential": False,
    },
]

OAUTH_PROVIDERS: dict[str, dict[str, Any]] = {
    "github": {
        "authorize_url": "https://github.com/login/oauth/authorize",
        "token_url": "https://github.com/login/oauth/access_token",
        "client_id_env": "GITHUB_OAUTH_CLIENT_ID",
        "client_secret_env": "GITHUB_OAUTH_CLIENT_SECRET",
        "scopes": ["read:user", "repo"],
        "scope_labels": ["Read your profile", "Access repositories (writes still need OAE approval)"],
    },
    "vercel": {
        "authorize_url": "https://vercel.com/integrations/oae/new",  # documented external install flow
        "token_url": "https://api.vercel.com/v2/oauth/access_token",
        "client_id_env": "VERCEL_OAUTH_CLIENT_ID",
        "client_secret_env": "VERCEL_OAUTH_CLIENT_SECRET",
        "scopes": [],
        "scope_labels": ["Access your Vercel projects and deployments (writes still need OAE approval)"],
    },
}

def oauth_config(kind: str) -> dict | None:
    provider = OAUTH_PROVIDERS.get(kind)
    if not provider:
        return None
    client_id = os.getenv(provider["client_id_env"], "").strip().strip('"').strip("'").strip()
    client_secret = os.getenv(provider["client_secret_env"], "").strip().strip('"').strip("'").strip()
    if not client_id or not client_secret:
        return None
    return {**provider, "client_id": client_id, "client_secret": client_secret}

def catalog_public() -> list[dict[str, Any]]:
    out = []
    for entry in CATALOG:
        item = dict(entry)
        kind = str(item["kind"])
        item["category"] = {"github": "Code", "vercel": "Deployment", "mcp_http": "AI tools", "http_api": "APIs", "web": "Web"}[kind]
        item["icon"] = {"github": "GH", "vercel": "Vc", "mcp_http": "MCP", "http_api": "API", "web": "Web"}[kind]
        methods = []
        if kind in OAUTH_PROVIDERS:
            methods.append({"type": "oauth", "label": f"Connect with {item['name']}",
                            "available": oauth_config(kind) is not None,
                            "scopes": OAUTH_PROVIDERS[kind]["scope_labels"],
                            "setup_hint": None if oauth_config(kind) else
                            f"One-click {item['name']} sign-in is not set up yet. Token connect works today."})
        methods.append({"type": "token" if kind in ("github", "vercel") else "direct",
                        "label": "Connect with token" if kind in ("github", "vercel") else "Connect",
                        "available": True, "scopes": []})
        item["auth_methods"] = methods
        item["tools"] = [{"name": t["name"], "read_only": t["read_only"]} for t in BUILTIN_TOOLS.get(kind, [])]
        out.append(item)
    return out

BUILTIN_TOOLS: dict[str, list[dict[str, Any]]] = {
    "github": [
        {"name": "whoami", "description": "Connected GitHub account", "read_only": True,
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "list_repositories", "description": "List repositories for the connected account or an owner", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"owner": {"type": "string"}}}},
        {"name": "get_repository", "description": "Get owner/repo metadata", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"repository": {"type": "string"}}, "required": ["repository"]}},
        {"name": "list_issues", "description": "List open issues for owner/repo", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"repository": {"type": "string"}}, "required": ["repository"]}},
        {"name": "create_issue", "description": "Create an issue (write, approval required)", "read_only": False,
         "inputSchema": {"type": "object", "properties": {"repository": {"type": "string"}, "title": {"type": "string"}, "body": {"type": "string"}}, "required": ["repository", "title"]}},
    ],
    "vercel": [
        {"name": "whoami", "description": "Connected Vercel account", "read_only": True,
         "inputSchema": {"type": "object", "properties": {}}},
        {"name": "list_projects", "description": "List Vercel projects", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"team_id": {"type": "string"}}}},
        {"name": "list_deployments", "description": "List recent deployments, optionally for a project", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"project_id": {"type": "string"}, "team_id": {"type": "string"}}}},
        {"name": "get_deployment", "description": "Get one deployment by id or URL", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"deployment_id": {"type": "string"}, "team_id": {"type": "string"}}, "required": ["deployment_id"]}},
        {"name": "create_deployment", "description": "Create a deployment (write, approval required)", "read_only": False,
         "inputSchema": {"type": "object", "properties": {"name": {"type": "string"}, "target": {"type": "string", "enum": ["production", "preview"]}, "git_source": {"type": "object"}, "team_id": {"type": "string"}}, "required": ["name"]}},
    ],
    "http_api": [
        {"name": "request", "description": "HTTP request under the connection base URL; non-GET needs approval", "read_only": False,
         "inputSchema": {"type": "object", "properties": {"method": {"type": "string"}, "path": {"type": "string"}, "json": {"type": "object"}}, "required": ["path"]}},
    ],
    "web": [
        {"name": "fetch_url", "description": "Fetch a public https page as text", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
        {"name": "search_web", "description": "Search the web, return result titles/links", "read_only": True,
         "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}},
    ],
    "mcp_http": [],
}


class ConnectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    kind: str = Field(min_length=2, max_length=32)
    name: str = Field(min_length=2, max_length=120)
    base_url: str | None = Field(default=None, max_length=2048)
    credential: str | None = Field(default=None, max_length=4096)


class ToolCallCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    arguments: dict[str, Any] = Field(default_factory=dict)


class ApprovalDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str | None = Field(default=None, max_length=500)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# --------------------------------------------------------------------------
# Credential encryption: encrypt-then-MAC with an HMAC keystream.
# Key = SHA256(server secret || tenant); nonce random per credential.
# --------------------------------------------------------------------------

def _secrets() -> list[bytes]:
    """All configured server secrets, primary first.

    The API project and background worker are separate deployments; if one
    has API_KEY_PEPPER set and the other only SECRET_KEY (or values were
    pasted in swapped slots), a credential encrypted by one must still
    decrypt on the other. Trying every configured secret heals that parity
    gap without invalidating existing credentials.
    """
    values = [settings.api_key_pepper, os.getenv("SECRET_KEY", "").strip(),
              os.getenv("API_KEY_PEPPER", "").strip()]
    out: list[bytes] = []
    for value in values:
        if value and value.encode() not in out:
            out.append(value.encode())
    if not out:
        if settings.app_env == "production":
            raise HTTPException(503, "Credential encryption requires API_KEY_PEPPER or SECRET_KEY in production.")
        out.append(b"oae-dev-tool-credential-secret")
    return out


def _secret() -> bytes:
    return _secrets()[0]


def encrypt_credential(tenant_id: str, plaintext: str) -> str:
    key = hashlib.sha256(_secret() + b"|tool-cred|" + tenant_id.encode()).digest()
    nonce = secrets.token_bytes(16)
    data = plaintext.encode()
    stream = b"".join(
        hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
        for i in range((len(data) // 32) + 1)
    )[: len(data)]
    cipher = bytes(a ^ b for a, b in zip(data, stream))
    tag = hmac.new(key, b"tag|" + nonce + cipher, hashlib.sha256).digest()
    return "v1." + base64.urlsafe_b64encode(nonce + tag + cipher).decode()


def decrypt_credential(tenant_id: str, stored: str) -> str:
    if not stored.startswith("v1."):
        raise HTTPException(503, "Stored credential format is not recognised.")
    try:
        raw = base64.urlsafe_b64decode(stored[3:].encode())
    except Exception as exc:
        # Corrupt stored value must surface as JSON detail, not an
        # unhandled 500 the gateway masks as an HTML 502.
        raise HTTPException(
            503,
            "A saved connection key could not be read on this server. "
            "Reconnect it once (Tools → Connect) and it will work again.",
        ) from exc
    if len(raw) < 48:
        raise HTTPException(
            503,
            "A saved connection key could not be read on this server. "
            "Reconnect it once (Tools → Connect) and it will work again.",
        )
    nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
    for secret in _secrets():
        key = hashlib.sha256(secret + b"|tool-cred|" + tenant_id.encode()).digest()
        expected = hmac.new(key, b"tag|" + nonce + cipher, hashlib.sha256).digest()
        if hmac.compare_digest(tag, expected):
            stream = b"".join(
                hmac.new(key, nonce + i.to_bytes(4, "big"), hashlib.sha256).digest()
                for i in range((len(cipher) // 32) + 1)
            )[: len(cipher)]
            try:
                return bytes(a ^ b for a, b in zip(cipher, stream)).decode()
            except UnicodeDecodeError as exc:
                raise HTTPException(
                    503,
                    "A saved connection key could not be read on this server. "
                    "Reconnect it once (Tools → Connect) and it will work again.",
                ) from exc
    raise HTTPException(
        503,
        "A saved connection key could not be read on this server. "
        "Reconnect it once (Tools → Connect) and it will work again.",
    )


# --------------------------------------------------------------------------
# SSRF-guarded outbound HTTP
# --------------------------------------------------------------------------

def validate_public_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme not in ("https", "http") or not parsed.hostname:
        raise HTTPException(422, "URL must be an absolute http(s) URL.")
    if parsed.username or parsed.password:
        raise HTTPException(422, "URLs with embedded credentials are not allowed.")
    if parsed.scheme == "http" and settings.app_env == "production":
        raise HTTPException(422, "Only https tool URLs are allowed in production.")
    host = parsed.hostname.lower()
    if host in ("localhost",) or host.endswith((".local", ".internal")):
        if settings.app_env == "production":
            raise HTTPException(422, "Private tool hosts are not allowed.")
        return url
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise HTTPException(422, f"Tool host does not resolve: {host}") from exc
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            if settings.app_env == "production":
                raise HTTPException(422, "Tool host resolves to a private address.")
    return url


def _http_request(method: str, url: str, *, headers=None, json_body=None) -> httpx.Response:
    """One guarded request; redirects followed manually with re-validation."""
    current = validate_public_url(url)
    for _ in range(4):
        try:
            with httpx.Client(timeout=HTTP_TIMEOUT_SECONDS, follow_redirects=False) as client:
                response = client.request(method, current, headers=headers or {}, json=json_body)
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            raise HTTPException(502, f"Tool server unreachable: {type(exc).__name__}. Check the URL/token and test again.") from exc
        if response.status_code in (301, 302, 303, 307, 308) and response.headers.get("location"):
            current = validate_public_url(urljoin(current, response.headers["location"]))
            if response.status_code == 303:
                method, json_body = "GET", None
            continue
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise HTTPException(502, "Tool response exceeded the size limit.")
        return response
    raise HTTPException(502, "Tool request redirected too many times.")


# --------------------------------------------------------------------------
# Schema
# --------------------------------------------------------------------------

_SQLITE_DDL = (
    """CREATE TABLE IF NOT EXISTS tool_connections (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
        name TEXT NOT NULL, base_url TEXT, credential_encrypted TEXT,
        status TEXT NOT NULL, tools TEXT NOT NULL DEFAULT '[]',
        created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        auth_method TEXT NOT NULL DEFAULT 'token', account_label TEXT,
        scopes TEXT NOT NULL DEFAULT '[]', last_tested_at TEXT, last_error TEXT,
        provider_metadata TEXT NOT NULL DEFAULT '{}',
        UNIQUE (tenant_id, id))""",
    """CREATE TABLE IF NOT EXISTS tool_call_approvals (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, connection_id TEXT NOT NULL,
        tool_name TEXT NOT NULL, arguments TEXT NOT NULL, status TEXT NOT NULL,
        requested_by TEXT NOT NULL, decided_by TEXT, self_approved INTEGER NOT NULL DEFAULT 0,
        result TEXT, created_at TEXT NOT NULL, decided_at TEXT,
        UNIQUE (tenant_id, id))""",
    """CREATE TABLE IF NOT EXISTS tool_connection_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,
        tenant_id TEXT NOT NULL, connection_id TEXT, event_type TEXT NOT NULL,
        principal_id TEXT, detail TEXT NOT NULL, created_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_tool_connections_tenant ON tool_connections(tenant_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tool_approvals_tenant ON tool_call_approvals(tenant_id, status, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tool_events_tenant ON tool_connection_events(tenant_id, seq DESC)",
)
_POSTGRES_DDL = tuple(
    stmt.replace("seq INTEGER PRIMARY KEY AUTOINCREMENT", "seq BIGSERIAL PRIMARY KEY")
    for stmt in _SQLITE_DDL
) + (
    "ALTER TABLE tool_connections ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE tool_call_approvals ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE tool_connection_events ENABLE ROW LEVEL SECURITY",
    "ALTER TABLE tool_connections FORCE ROW LEVEL SECURITY",
    "ALTER TABLE tool_call_approvals FORCE ROW LEVEL SECURITY",
    "ALTER TABLE tool_connection_events FORCE ROW LEVEL SECURITY",
    "DROP POLICY IF EXISTS tool_connections_tenant_isolation ON tool_connections",
    """CREATE POLICY tool_connections_tenant_isolation ON tool_connections
        USING (tenant_id = current_setting('oae.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('oae.tenant_id', true))""",
    "DROP POLICY IF EXISTS tool_call_approvals_tenant_isolation ON tool_call_approvals",
    """CREATE POLICY tool_call_approvals_tenant_isolation ON tool_call_approvals
        USING (tenant_id = current_setting('oae.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('oae.tenant_id', true))""",
    "DROP POLICY IF EXISTS tool_connection_events_tenant_isolation ON tool_connection_events",
    """CREATE POLICY tool_connection_events_tenant_isolation ON tool_connection_events
        USING (tenant_id = current_setting('oae.tenant_id', true))
        WITH CHECK (tenant_id = current_setting('oae.tenant_id', true))""",
)

_ENSURE_LOCK = threading.Lock()
_ENSURED: set[str] = set()


def _ensure_tables() -> None:
    backend = settings.database_backend
    key = f"{backend}:{settings.resolved_database_url}"
    with _ENSURE_LOCK:
        if key in _ENSURED:
            return
        with db() as conn:
            if backend == "postgres":
                exists = conn.execute(
                    "SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() "
                    "AND table_name = 'tool_connections'"
                ).fetchone()
                if not exists:
                    conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('oae:tool-connections', 0))")
                    for statement in _POSTGRES_DDL:
                        conn.execute(statement)
            else:
                for statement in _SQLITE_DDL:
                    conn.execute(statement)
            _add_missing_columns(conn, backend)
        _ENSURED.add(key)


_META_COLUMNS = {
    "auth_method": "TEXT NOT NULL DEFAULT 'token'", "account_label": "TEXT",
    "scopes": "TEXT NOT NULL DEFAULT '[]'", "last_tested_at": "TEXT", "last_error": "TEXT",
    "provider_metadata": "TEXT NOT NULL DEFAULT '{}'",
}

def _add_missing_columns(conn, backend: str) -> None:
    if backend == "postgres":
        rows = conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() "
            "AND table_name='tool_connections'").fetchall()
        existing = {str(r[0]) for r in rows}
        missing = [c for c in _META_COLUMNS if c not in existing]
        if missing:
            conn.execute("SELECT pg_advisory_xact_lock(hashtextextended('oae:tool-connections-meta', 0))")
            for col in missing:
                conn.execute(f"ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS {col} {_META_COLUMNS[col]}")
    else:
        existing = {str(r[1]) for r in conn.execute("PRAGMA table_info(tool_connections)").fetchall()}
        for col, ddl in _META_COLUMNS.items():
            if col not in existing:
                conn.execute(f"ALTER TABLE tool_connections ADD COLUMN {col} {ddl}")

def _json(value: Any, default: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value) if value else default
    return value if value is not None else default


def _audit(tenant_id, connection_id, event_type, principal_id, detail: dict) -> None:
    with db(tenant_id) as conn:
        conn.execute(
            "INSERT INTO tool_connection_events(id,tenant_id,connection_id,event_type,principal_id,detail,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (str(uuid4()), tenant_id, connection_id, event_type, principal_id,
             json.dumps(detail)[:4000], _now()),
        )


def _row_to_connection(row) -> dict[str, Any]:
    return {
        "id": str(row[0]), "kind": str(row[2]), "name": str(row[3]),
        "base_url": row[4], "has_credential": bool(row[5]),
        "status": str(row[6]), "tools": _json(row[7], []),
        "created_by": str(row[8]), "created_at": str(row[9]), "updated_at": str(row[10]),
        "auth_method": str(row[11] or "token"), "account_label": row[12],
        "scopes": _json(row[13], []), "last_tested_at": row[14], "last_error": row[15],
        "health": ("connected" if str(row[6]) == "connected" else str(row[6])),
        "provider_metadata": _json(row[16], {}) if len(row) > 16 else {},
    }


_COLS = "id,tenant_id,kind,name,base_url,credential_encrypted,status,tools,created_by,created_at,updated_at,auth_method,account_label,scopes,last_tested_at,last_error,provider_metadata"


def _get_connection(tenant_id: str, connection_id: str) -> dict[str, Any]:
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            f"SELECT {_COLS} FROM tool_connections WHERE tenant_id=? AND id=?",
            (tenant_id, connection_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Tool connection not found.")
    connection = _row_to_connection(row)
    connection["_credential_encrypted"] = row[5]
    return connection


def _public(connection: dict) -> dict:
    return {k: v for k, v in connection.items() if not k.startswith("_")}


def tool_is_read_only(connection: dict, tool_name: str, arguments: dict) -> bool:
    for tool in connection.get("tools") or BUILTIN_TOOLS.get(connection["kind"], []):
        if tool.get("name") == tool_name:
            if "read_only" in tool:
                if connection["kind"] == "http_api" and tool_name == "request":
                    return str(arguments.get("method", "GET")).upper() in ("GET", "HEAD")
                return bool(tool["read_only"])
            annotations = tool.get("annotations") or {}
            if annotations.get("readOnlyHint") is True:
                return True
            if annotations.get("readOnlyHint") is False:
                return False
            break
    return not _WRITE_NAME.search(tool_name)


# --------------------------------------------------------------------------
# Tool execution backends
# --------------------------------------------------------------------------

def _mcp_rpc(connection: dict, credential: str | None, method: str, params: dict, session: dict) -> Any:
    if not connection.get("base_url"):
        raise HTTPException(422, "This MCP connection has no server URL. Reconnect it with the server URL.")
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if credential:
        headers["Authorization"] = f"Bearer {credential}"
    if session.get("id"):
        headers["Mcp-Session-Id"] = session["id"]
    payload = {"jsonrpc": "2.0", "id": str(uuid4()), "method": method, "params": params}
    response = _http_request("POST", connection["base_url"], headers=headers, json_body=payload)
    if response.headers.get("mcp-session-id"):
        session["id"] = response.headers["mcp-session-id"]
    if response.status_code >= 400:
        raise HTTPException(502, f"MCP server returned HTTP {response.status_code}.")
    text = response.text.strip()
    if not text:
        return {}
    message = None
    if text.startswith("{"):
        try:
            message = json.loads(text)
        except json.JSONDecodeError as exc:
            # HTML error pages / truncated JSON from the MCP server must
            # reach the user as JSON detail, not an unhandled 500 that
            # the gateway masks as an HTML 502.
            raise HTTPException(
                502,
                "MCP server returned an unreadable (non-JSON) response. "
                "Check the server URL/token and test again.",
            ) from exc
    else:  # SSE framing
        for line in text.splitlines():
            if line.startswith("data:"):
                try:
                    candidate = json.loads(line[5:].strip())
                except json.JSONDecodeError:
                    continue
                if isinstance(candidate, dict) and ("result" in candidate or "error" in candidate):
                    message = candidate
    if not isinstance(message, dict):
        raise HTTPException(502, "MCP server returned an unreadable response.")
    if message.get("error"):
        raise HTTPException(502, f"MCP tool error: {str(message['error'])[:300]}")
    result = message.get("result") or {}
    if isinstance(result, dict) and result.get("isError"):
        # MCP tool-level failure rides inside a 200 result; surfacing it as
        # success made "Try it" claim ✓ for a failed call.
        detail = ""
        for part in result.get("content") or []:
            if isinstance(part, dict) and part.get("text"):
                detail = str(part["text"])[:300]
                break
        raise HTTPException(502, f"MCP tool reported an error{': ' + detail if detail else '.'}")
    return result


def _mcp_session(connection: dict, credential: str | None) -> dict:
    session: dict = {}
    _mcp_rpc(connection, credential, "initialize", {
        "protocolVersion": "2025-06-18", "capabilities": {},
        "clientInfo": {"name": "oae-core", "version": "0.6.0"},
    }, session)
    try:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        if session.get("id"):
            headers["Mcp-Session-Id"] = session["id"]
        _http_request("POST", connection["base_url"], headers=headers,
                      json_body={"jsonrpc": "2.0", "method": "notifications/initialized"})
    except HTTPException:
        pass
    return session


def validate_builtin(kind: str, credential: str | None) -> dict[str, Any]:
    """Real credential check so 'connected' is never claimed for a bad token."""
    if kind == "github":
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "oae-core"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
            response = _http_request("GET", "https://api.github.com/user", headers=headers)
            if response.status_code in (401, 403):
                raise HTTPException(422, "GitHub token was not accepted. Create a token at github.com/settings/tokens and try again.")
        else:
            response = _http_request("GET", "https://api.github.com/rate_limit", headers=headers)
        if response.status_code >= 400:
            raise HTTPException(502, f"GitHub returned HTTP {response.status_code} while validating the connection.")
        account = None
        scopes: list[str] = []
        if credential:
            try:
                account = response.json().get("login")
            except ValueError:
                pass
            scopes = [x.strip() for x in response.headers.get("x-oauth-scopes", "").split(",") if x.strip()]
        return {"account_label": account, "scopes": scopes}
    elif kind == "vercel":
        if not credential:
            raise HTTPException(422, "credential (Vercel API token) is required for this kind.")
        response = _http_request("GET", "https://api.vercel.com/v2/user",
                                 headers={"Authorization": f"Bearer {credential}", "User-Agent": "oae-core"})
        if response.status_code in (401, 403):
            raise HTTPException(422, "Vercel token was not accepted. Create a token at vercel.com/account/tokens and try again.")
        if response.status_code >= 400:
            raise HTTPException(502, f"Vercel returned HTTP {response.status_code} while validating the connection.")
        account = None
        try:
            user = response.json().get("user") or {}
            account = user.get("username") or user.get("email") or user.get("name")
        except ValueError:
            pass
        return {"account_label": account, "scopes": []}
    return {"account_label": None, "scopes": []}


def discover_tools(connection: dict, credential: str | None) -> list[dict[str, Any]]:
    if connection["kind"] != "mcp_http":
        info = validate_builtin(connection["kind"], credential)
        connection["_account_info"] = info
        return [dict(tool) for tool in BUILTIN_TOOLS[connection["kind"]]]
    session = _mcp_session(connection, credential)
    result = _mcp_rpc(connection, credential, "tools/list", {}, session)
    tools = []
    for tool in (result.get("tools") or [])[:200]:
        if not isinstance(tool, dict) or not tool.get("name"):
            continue
        annotations = tool.get("annotations") or {}
        read_only = annotations.get("readOnlyHint")
        if read_only is None:
            read_only = not _WRITE_NAME.search(str(tool["name"]))
        tools.append({
            "name": str(tool["name"])[:128],
            "description": str(tool.get("description") or "")[:500],
            "inputSchema": tool.get("inputSchema") or {"type": "object"},
            "annotations": annotations,
            "read_only": bool(read_only),
        })
    return tools


def _response_json(response: httpx.Response, provider: str) -> Any:
    try:
        return response.json()
    except ValueError as exc:
        raise HTTPException(
            502,
            f"{provider} returned an unreadable (non-JSON) response. "
            "Test the connection again.",
        ) from exc


def execute_tool(connection: dict, credential: str | None, tool_name: str, arguments: dict) -> Any:
    kind = connection["kind"]
    if kind == "mcp_http":
        session = _mcp_session(connection, credential)
        return _mcp_rpc(connection, credential, "tools/call",
                        {"name": tool_name, "arguments": arguments}, session)
    if kind == "github":
        repo = str(arguments.get("repository") or "")
        if not repo and arguments.get("owner") and (arguments.get("repo") or arguments.get("name")):
            repo = f"{arguments['owner']}/{arguments.get('repo') or arguments.get('name')}"
        if tool_name in ("get_repository", "list_issues", "create_issue") and not re.fullmatch(r"[\w.-]+/[\w.-]+", repo):
            raise HTTPException(422, "repository must be owner/name.")
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "oae-core"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        if tool_name == "whoami":
            if not credential:
                return {"account": None, "detail": "Public GitHub connection (no account). Connect with GitHub sign-in or a token for private access."}
            response = _http_request("GET", "https://api.github.com/user", headers=headers)
        elif tool_name == "list_repositories":
            owner = str(arguments.get("owner") or "")
            if owner:
                if not re.fullmatch(r"[\w.-]+", owner):
                    raise HTTPException(422, "owner is invalid.")
                response = _http_request("GET", f"https://api.github.com/users/{owner}/repos?per_page=30&sort=updated", headers=headers)
            elif credential:
                response = _http_request("GET", "https://api.github.com/user/repos?per_page=30&sort=updated", headers=headers)
            else:
                raise HTTPException(422, "owner is required for a public GitHub connection.")
        elif tool_name == "get_repository":
            response = _http_request("GET", f"https://api.github.com/repos/{repo}", headers=headers)
        elif tool_name == "list_issues":
            response = _http_request("GET", f"https://api.github.com/repos/{repo}/issues?state=open&per_page=20", headers=headers)
        elif tool_name == "create_issue":
            response = _http_request("POST", f"https://api.github.com/repos/{repo}/issues", headers=headers,
                                     json_body={"title": str(arguments.get("title") or "")[:256],
                                                "body": str(arguments.get("body") or "")[:10000]})
        else:
            raise HTTPException(404, "Unknown GitHub tool.")
        if response.status_code >= 400:
            raise HTTPException(502, f"GitHub returned HTTP {response.status_code}.")
        return _response_json(response, "GitHub")
    if kind == "vercel":
        if not credential:
            raise HTTPException(422, "Vercel connection needs an API token credential.")
        headers = {"Authorization": f"Bearer {credential}", "User-Agent": "oae-core"}
        team = str(arguments.get("team_id") or (connection.get("provider_metadata") or {}).get("team_id") or "")
        if team and not re.fullmatch(r"[\w-]+", team):
            raise HTTPException(422, "team_id is invalid.")
        suffix = f"?teamId={quote(team)}" if team else ""
        if tool_name == "whoami":
            response = _http_request("GET", "https://api.vercel.com/v2/user", headers=headers)
        elif tool_name == "list_projects":
            response = _http_request("GET", f"https://api.vercel.com/v9/projects{suffix}", headers=headers)
        elif tool_name == "list_deployments":
            project = str(arguments.get("project_id") or "")
            if project and not re.fullmatch(r"[\w.-]+", project):
                raise HTTPException(422, "project_id is invalid.")
            query = "&".join(x for x in [f"teamId={quote(team)}" if team else "", f"projectId={quote(project)}" if project else "", "limit=20"] if x)
            response = _http_request("GET", f"https://api.vercel.com/v6/deployments?{query}", headers=headers)
        elif tool_name == "get_deployment":
            dep = str(arguments.get("deployment_id") or "")
            if not re.fullmatch(r"[\w.-]+", dep):
                raise HTTPException(422, "deployment_id is invalid.")
            response = _http_request("GET", f"https://api.vercel.com/v13/deployments/{quote(dep)}{suffix}", headers=headers)
        elif tool_name == "create_deployment":
            name = str(arguments.get("name") or "")
            if not re.fullmatch(r"[\w.-]+", name):
                raise HTTPException(422, "name is invalid.")
            target = str(arguments.get("target") or "preview")
            if target not in ("production", "preview"):
                raise HTTPException(422, "target must be production or preview.")
            deploy_body: dict[str, Any] = {"name": name, "target": target}
            git_source = arguments.get("git_source")
            if git_source is not None:
                if not isinstance(git_source, dict):
                    raise HTTPException(422, "git_source must be an object.")
                deploy_body["gitSource"] = git_source
            response = _http_request("POST", f"https://api.vercel.com/v13/deployments{suffix}", headers=headers, json_body=deploy_body)
        else:
            raise HTTPException(404, "Unknown Vercel tool.")
        if response.status_code >= 400:
            raise HTTPException(502, f"Vercel returned HTTP {response.status_code}.")
        return _response_json(response, "Vercel")
    if kind == "http_api":
        if tool_name != "request":
            raise HTTPException(404, "Unknown HTTP tool.")
        method = str(arguments.get("method") or "GET").upper()
        if method not in ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"):
            raise HTTPException(422, "Unsupported HTTP method.")
        path = str(arguments.get("path") or "/")
        if not path.startswith("/") or path.startswith("//"):
            raise HTTPException(422, "path must start with a single /.")
        if not connection.get("base_url"):
            raise HTTPException(422, "This HTTP connection has no base URL. Reconnect it with a base URL.")
        base = connection["base_url"].rstrip("/")
        url = validate_public_url(base + path)
        if urlparse(url).netloc != urlparse(base).netloc:
            raise HTTPException(422, "path escapes the connection base URL.")
        headers = {"User-Agent": "oae-core"}
        if credential:
            headers["Authorization"] = f"Bearer {credential}"
        response = _http_request(method, url, headers=headers,
                                 json_body=arguments.get("json") if method not in ("GET", "HEAD") else None)
        try:
            body: Any = response.json()
        except ValueError:
            body = response.text[:20000]
        return {"status": response.status_code, "body": body}
    if kind == "web":
        if tool_name in ("fetch_url", "fetch"):
            response = _http_request("GET", str(arguments.get("url") or ""),
                                     headers={"User-Agent": "oae-core"})
            if response.status_code >= 400:
                raise HTTPException(502, f"Web fetch returned HTTP {response.status_code}.")
            text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", response.text, flags=re.S | re.I)
            text = re.sub(r"<[^>]+>", " ", text)
            return {"status": response.status_code,
                    "text": re.sub(r"\s+", " ", text).strip()[:20000]}
        if tool_name in ("search_web", "search"):
            query = quote(str(arguments.get("query") or "")[:300])
            response = _http_request("GET", f"https://html.duckduckgo.com/html/?q={query}",
                                     headers={"User-Agent": "oae-core"})
            if response.status_code >= 400:
                raise HTTPException(502, f"Web search returned HTTP {response.status_code}.")
            results = [
                {"title": re.sub(r"<[^>]+>", "", title).strip(), "url": url}
                for url, title in re.findall(r'class="result__a" href="([^"]+)"[^>]*>(.*?)</a>', response.text)[:10]
            ]
            return {"results": results}
        raise HTTPException(404, "Unknown web tool.")
    raise HTTPException(422, "Unknown connection kind.")


def _credential_for(connection: dict, tenant_id: str) -> str | None:
    stored = connection.get("_credential_encrypted")
    return decrypt_credential(tenant_id, stored) if stored else None


def _verify_connection(
    connection: dict, credential: str | None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Prove a connection works before anyone claims 'connected'.

    MCP: initialize + tools/list. GitHub/Vercel: provider validation.
    HTTP API: base URL reachable and credential not rejected.
    Web: no credential/account to verify.
    Raises HTTPException with JSON detail on any failure.
    """
    kind = connection["kind"]
    try:
        if kind in ("mcp_http", "github", "vercel", "web"):
            tools = discover_tools(connection, credential)
            return tools, dict(connection.get("_account_info") or {})
        if kind == "http_api":
            if not connection.get("base_url"):
                raise HTTPException(
                    422, "This HTTP connection has no base URL. "
                    "Reconnect it with a base URL.")
            validate_public_url(connection["base_url"])
            headers = {"User-Agent": "oae-core"}
            if credential:
                headers["Authorization"] = f"Bearer {credential}"
            response = _http_request("GET", connection["base_url"], headers=headers)
            if response.status_code in (401, 403) and credential:
                raise HTTPException(
                    422, "The API rejected this credential (HTTP "
                    f"{response.status_code}). Paste a valid token and reconnect.")
            if response.status_code >= 500:
                raise HTTPException(
                    502, f"API base URL returned HTTP {response.status_code}. "
                    "Check the URL and test again.")
            return [dict(t) for t in BUILTIN_TOOLS[kind]], {}
        raise HTTPException(422, "Unknown connection kind.")
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("connection_verify_failed kind=%s", kind)
        raise HTTPException(
            502,
            f"Connection could not be verified ({type(exc).__name__}). "
            "Check the URL/token and test again.",
        ) from exc


def _run_call(principal: TenantPrincipal, connection: dict, tool_name: str, arguments: dict) -> Any:
    started = time.monotonic()
    args_hash = hashlib.sha256(json.dumps(arguments, sort_keys=True, default=str).encode()).hexdigest()
    try:
        result = execute_tool(connection, _credential_for(connection, principal.tenant_id), tool_name, arguments)
    except HTTPException as exc:
        _audit(principal.tenant_id, connection["id"], "tool_call_failed", principal.principal_id,
               {"tool": tool_name, "arguments_sha256": args_hash, "error": str(exc.detail)[:300]})
        raise
    except Exception as exc:
        # Code-caused failures (bad stored data, unexpected provider
        # shapes) must return JSON detail, not an unhandled 500 that
        # the gateway masks as an HTML 502 with no explanation.
        logger.exception("tool_call_failed kind=%s tool=%s", connection.get("kind"), tool_name)
        _audit(principal.tenant_id, connection["id"], "tool_call_failed", principal.principal_id,
               {"tool": tool_name, "arguments_sha256": args_hash,
                "error": f"{type(exc).__name__}"[:300]})
        raise HTTPException(
            502,
            f"Tool call failed ({type(exc).__name__}). "
            "Test the connection, then try again.",
        ) from exc
    _audit(principal.tenant_id, connection["id"], "tool_call_executed", principal.principal_id,
           {"tool": tool_name, "arguments_sha256": args_hash,
            "duration_ms": int((time.monotonic() - started) * 1000)})
    return result


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------

@router.get("/v1/tool-connections/catalog")
def catalog(principal: TenantPrincipal = Depends(require_principal)):
    return {"catalog": catalog_public()}


@router.post("/v1/tool-connections", status_code=201)
def create_connection(body: ConnectionCreate, principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    _ensure_tables()
    if body.kind not in KINDS:
        raise HTTPException(422, f"kind must be one of {', '.join(KINDS)}.")
    base_url = None
    if body.kind in ("mcp_http", "http_api"):
        if not body.base_url:
            raise HTTPException(422, "base_url is required for this kind.")
        base_url = validate_public_url(body.base_url)
    elif body.kind == "github":
        base_url = "https://api.github.com"
    elif body.kind == "vercel":
        base_url = "https://api.vercel.com"
    account_info: dict[str, Any] = {}
    if body.kind == "github" or (body.kind == "vercel" and body.credential):
        account_info = validate_builtin(body.kind, body.credential)
    # Re-tapping "Connect now" (or resubmitting the form) used to mint a
    # duplicate row every time. Same kind+name+base_url is the same
    # connection: refresh it (reconnecting if disconnected, replacing the
    # credential only when a new one was supplied) instead of duplicating.
    with db(principal.tenant_id) as conn:
        existing = conn.execute(
            f"SELECT {_COLS} FROM tool_connections WHERE tenant_id=? AND kind=? AND name=? "
            "AND COALESCE(base_url,'')=COALESCE(?,'') ORDER BY created_at DESC",
            (principal.tenant_id, body.kind, body.name, base_url),
        ).fetchone()
    if not existing and body.kind == "vercel" and not body.credential:
        raise HTTPException(422, "credential (Vercel API token) is required for this kind.")
    if existing:
        # Re-tapping Connect is a reconnect: verify with the effective
        # credential (new one if supplied, otherwise the preserved
        # stored one) before claiming connected. MCP previously came
        # back "untested"/stale-connected with its credential wiped.
        existing_id = str(existing[0])
        existing_conn = _row_to_connection(existing)
        existing_conn["_credential_encrypted"] = existing[5]
        effective = body.credential or _credential_for(existing_conn, principal.tenant_id)
        if body.kind == "vercel" and not effective:
            raise HTTPException(422, "Vercel needs a token to reconnect. Paste a token from vercel.com/account/tokens.")
        try:
            tools, info = _verify_connection(
                {**existing_conn, "base_url": base_url}, effective)
        except HTTPException as exc:
            with db(principal.tenant_id) as conn:
                conn.execute(
                    "UPDATE tool_connections SET status='error',last_tested_at=?,"
                    "last_error=?,updated_at=? WHERE tenant_id=? AND id=?",
                    (_now(), str(exc.detail)[:300], _now(),
                     principal.tenant_id, existing_id))
            _audit(principal.tenant_id, existing_id, "connection_reconnect_failed",
                   principal.principal_id,
                   {"kind": body.kind, "error": str(exc.detail)[:300]})
            raise
        account_info = info or account_info
        encrypted_new = encrypt_credential(principal.tenant_id, body.credential) if body.credential else None
        with db(principal.tenant_id) as conn:
            conn.execute(
                "UPDATE tool_connections SET status='connected',tools=?,"
                "credential_encrypted=COALESCE(?,credential_encrypted),"
                "auth_method=?,account_label=COALESCE(?,account_label),"
                "scopes=?,last_tested_at=?,last_error=NULL,updated_at=? "
                "WHERE tenant_id=? AND id=?",
                (json.dumps(tools), encrypted_new,
                 "token" if encrypted_new else str(existing[11] or "token"),
                 account_info.get("account_label"),
                 json.dumps(account_info.get("scopes") or _json(existing[13], [])),
                 _now(), _now(), principal.tenant_id, existing_id),
            )
        _audit(principal.tenant_id, existing_id, "connection_reconnected", principal.principal_id,
               {"kind": body.kind, "name": body.name, "deduplicated": True,
                "tool_count": len(tools)})
        return _public(_get_connection(principal.tenant_id, existing_id))
    connection_id = str(uuid4())
    encrypted = encrypt_credential(principal.tenant_id, body.credential) if body.credential else None
    tools = [dict(tool) for tool in BUILTIN_TOOLS[body.kind]]
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO tool_connections(id,tenant_id,kind,name,base_url,credential_encrypted,status,tools,created_by,created_at,updated_at,auth_method,account_label,scopes,last_tested_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (connection_id, principal.tenant_id, body.kind, body.name, base_url, encrypted,
             "connected" if body.kind not in ("mcp_http", "http_api") else "untested",
             json.dumps(tools), principal.principal_id, _now(), _now(),
             "token" if body.credential else "public", account_info.get("account_label"),
             json.dumps(account_info.get("scopes") or []), _now()),
        )
    _audit(principal.tenant_id, connection_id, "connection_created", principal.principal_id,
           {"kind": body.kind, "name": body.name, "has_credential": bool(encrypted)})
    return _public(_get_connection(principal.tenant_id, connection_id))


@router.get("/v1/tool-connections")
def list_connections(principal: TenantPrincipal = Depends(require_principal)):
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            f"SELECT {_COLS} FROM tool_connections WHERE tenant_id=? ORDER BY created_at DESC",
            (principal.tenant_id,),
        ).fetchall()
    return {"connections": [_row_to_connection(row) for row in rows]}


@router.delete("/v1/tool-connections/{connection_id}", status_code=204)
def delete_connection(connection_id: str, principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    _get_connection(principal.tenant_id, connection_id)
    with db(principal.tenant_id) as conn:
        conn.execute("DELETE FROM tool_connections WHERE tenant_id=? AND id=?",
                     (principal.tenant_id, connection_id))
    _audit(principal.tenant_id, connection_id, "connection_deleted", principal.principal_id, {})
    return None


@router.post("/v1/tool-connections/{connection_id}/test")
def test_connection(connection_id: str, principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    connection = _get_connection(principal.tenant_id, connection_id)
    if connection["status"] == "disconnected":
        raise HTTPException(409, "This connector is disconnected. Reconnect it before testing.")
    try:
        tools, info = _verify_connection(
            connection, _credential_for(connection, principal.tenant_id))
        status = "connected"
    except HTTPException as exc:
        tools, status = connection["tools"], "error"
        _audit(principal.tenant_id, connection_id, "connection_test_failed", principal.principal_id,
               {"error": str(exc.detail)[:300]})
        with db(principal.tenant_id) as conn:
            conn.execute("UPDATE tool_connections SET status=?,last_tested_at=?,last_error=?,updated_at=? WHERE tenant_id=? AND id=?",
                         (status, _now(), str(exc.detail)[:300], _now(), principal.tenant_id, connection_id))
        raise
    with db(principal.tenant_id) as conn:
        conn.execute("UPDATE tool_connections SET status=?,tools=?,account_label=COALESCE(?,account_label),"
                     "scopes=?,last_tested_at=?,last_error=NULL,updated_at=? WHERE tenant_id=? AND id=?",
                     (status, json.dumps(tools), info.get("account_label"),
                      json.dumps(info.get("scopes") or connection.get("scopes") or []),
                      _now(), _now(), principal.tenant_id, connection_id))
    _audit(principal.tenant_id, connection_id, "connection_tested", principal.principal_id,
           {"tool_count": len(tools)})
    return _public(_get_connection(principal.tenant_id, connection_id))


@router.get("/v1/tool-connections/{connection_id}/tools")
def list_tools(connection_id: str, principal: TenantPrincipal = Depends(require_principal)):
    connection = _get_connection(principal.tenant_id, connection_id)
    return {"tools": connection["tools"] or BUILTIN_TOOLS[connection["kind"]]}


@router.post("/v1/tool-connections/{connection_id}/tools/{tool_name}/call")
def call_tool(connection_id: str, tool_name: str, body: ToolCallCreate,
              principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    connection = _get_connection(principal.tenant_id, connection_id)
    if connection["status"] == "disconnected":
        raise HTTPException(409, "This connector is disconnected. Reconnect it before calling tools.")
    if connection["kind"] == "web":
        tool_name = {"fetch": "fetch_url", "search": "search_web"}.get(tool_name, tool_name)
    known = {tool["name"] for tool in connection["tools"] or BUILTIN_TOOLS[connection["kind"]]}
    if known and tool_name not in known:
        raise HTTPException(404, "Tool not found on this connection. Test the connection to discover tools.")
    if tool_is_read_only(connection, tool_name, body.arguments):
        result = _run_call(principal, connection, tool_name, body.arguments)
        return {"status": "executed", "tool": tool_name, "result": result}
    approval_id = str(uuid4())
    with db(principal.tenant_id) as conn:
        conn.execute(
            "INSERT INTO tool_call_approvals(id,tenant_id,connection_id,tool_name,arguments,status,requested_by,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (approval_id, principal.tenant_id, connection_id, tool_name,
             json.dumps(body.arguments), "pending", principal.principal_id, _now()),
        )
    _audit(principal.tenant_id, connection_id, "tool_call_approval_requested", principal.principal_id,
           {"tool": tool_name, "approval_id": approval_id})
    from fastapi.responses import JSONResponse
    return JSONResponse(status_code=202, content={
        "status": "awaiting_approval", "tool": tool_name, "approval_id": approval_id,
        "detail": "Write tools need approver approval before they run.",
    })


def _approval_row(tenant_id: str, approval_id: str):
    _ensure_tables()
    with db(tenant_id) as conn:
        row = conn.execute(
            "SELECT id,connection_id,tool_name,arguments,status,requested_by,decided_by,self_approved,result,created_at,decided_at "
            "FROM tool_call_approvals WHERE tenant_id=? AND id=?",
            (tenant_id, approval_id),
        ).fetchone()
    if not row:
        raise HTTPException(404, "Tool call approval not found.")
    return row


def _approval_public(row) -> dict[str, Any]:
    return {
        "id": str(row[0]), "connection_id": str(row[1]), "tool_name": str(row[2]),
        "arguments": _json(row[3], {}), "status": str(row[4]),
        "requested_by": str(row[5]), "decided_by": row[6],
        "self_approved": bool(row[7]), "result": _json(row[8], None),
        "created_at": str(row[9]), "decided_at": row[10],
    }


@router.get("/v1/tool-call-approvals")
def list_approvals(status: str | None = Query(default=None),
                   principal: TenantPrincipal = Depends(require_principal)):
    _ensure_tables()
    query = ("SELECT id,connection_id,tool_name,arguments,status,requested_by,decided_by,"
             "self_approved,result,created_at,decided_at FROM tool_call_approvals WHERE tenant_id=?")
    params: tuple = (principal.tenant_id,)
    if status:
        query += " AND status=?"
        params += (status,)
    query += " ORDER BY created_at DESC LIMIT 100"
    with db(principal.tenant_id) as conn:
        rows = conn.execute(query, params).fetchall()
    return {"approvals": [_approval_public(row) for row in rows]}


@router.post("/v1/tool-call-approvals/{approval_id}/approve")
def approve_call(approval_id: str, body: ApprovalDecision,
                 principal: TenantPrincipal = Depends(require_principal)):
    require_approver_principal(principal)
    row = _approval_row(principal.tenant_id, approval_id)
    if str(row[4]) != "pending":
        raise HTTPException(409, "Approval is not pending.")
    self_approved = str(row[5]) == principal.principal_id
    if self_approved and principal.role != "owner":
        raise HTTPException(403, "Self-approval is not allowed; another approver must decide.")
    connection = _get_connection(principal.tenant_id, str(row[1]))
    if connection["status"] == "disconnected":
        raise HTTPException(409, "This connector is disconnected. Reconnect it before approving tool calls.")
    # Atomically claim the approval before executing: two approvers racing
    # (or a double-tap) must not execute the write twice, and a disconnect
    # that landed first (cancelling pending approvals) must win. The
    # EXISTS guard also refuses the claim if the connection was
    # disconnected after the check above.
    with db(principal.tenant_id) as conn:
        claimed = conn.execute(
            "UPDATE tool_call_approvals SET status='executing',decided_by=?,self_approved=? "
            "WHERE tenant_id=? AND id=? AND status='pending' AND EXISTS ("
            "SELECT 1 FROM tool_connections WHERE tool_connections.tenant_id=tool_call_approvals.tenant_id "
            "AND tool_connections.id=tool_call_approvals.connection_id "
            "AND tool_connections.status!='disconnected')",
            (principal.principal_id, 1 if self_approved else 0,
             principal.tenant_id, approval_id),
        ).rowcount
    if claimed != 1:
        raise HTTPException(409, "Approval is no longer pending, or its connector was disconnected.")
    # Re-read after claiming: a disconnect between the first check and the
    # claim revokes the connection, and executing on the stale snapshot
    # would run a write the user just revoked.
    connection = _get_connection(principal.tenant_id, str(row[1]))
    if connection["status"] == "disconnected":
        with db(principal.tenant_id) as conn:
            conn.execute(
                "UPDATE tool_call_approvals SET status='cancelled',decided_at=? "
                "WHERE tenant_id=? AND id=? AND status='executing'",
                (_now(), principal.tenant_id, approval_id),
            )
        raise HTTPException(409, "This connector was disconnected before the approved call ran.")
    try:
        result = _run_call(principal, connection, str(row[2]), _json(row[3], {}))
    except Exception:
        # Execution failed: release the claim so an approver can retry,
        # unless a disconnect cancelled it in the meantime.
        with db(principal.tenant_id) as conn:
            conn.execute(
                "UPDATE tool_call_approvals SET status='pending',decided_by=NULL,self_approved=0 "
                "WHERE tenant_id=? AND id=? AND status='executing'",
                (principal.tenant_id, approval_id),
            )
        raise
    with db(principal.tenant_id) as conn:
        conn.execute(
            "UPDATE tool_call_approvals SET status='approved',decided_by=?,self_approved=?,result=?,decided_at=? "
            "WHERE tenant_id=? AND id=? AND status='executing'",
            (principal.principal_id, 1 if self_approved else 0,
             json.dumps(result, default=str)[:100000], _now(), principal.tenant_id, approval_id),
        )
    _audit(principal.tenant_id, str(row[1]), "tool_call_approved", principal.principal_id,
           {"tool": str(row[2]), "approval_id": approval_id, "self_approved": self_approved})
    return {"status": "executed", "tool": str(row[2]), "result": result,
            "self_approved": self_approved}


@router.post("/v1/tool-call-approvals/{approval_id}/reject")
def reject_call(approval_id: str, body: ApprovalDecision,
                principal: TenantPrincipal = Depends(require_principal)):
    require_approver_principal(principal)
    row = _approval_row(principal.tenant_id, approval_id)
    if str(row[4]) != "pending":
        raise HTTPException(409, "Approval is not pending.")
    with db(principal.tenant_id) as conn:
        rejected = conn.execute(
            "UPDATE tool_call_approvals SET status='rejected',decided_by=?,decided_at=? "
            "WHERE tenant_id=? AND id=? AND status='pending'",
            (principal.principal_id, _now(), principal.tenant_id, approval_id),
        ).rowcount
    if rejected != 1:
        raise HTTPException(409, "Approval is not pending.")
    _audit(principal.tenant_id, str(row[1]), "tool_call_rejected", principal.principal_id,
           {"tool": str(row[2]), "approval_id": approval_id})
    return {"status": "rejected", "tool": str(row[2])}



class OAuthStart(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    name: str = Field(default="", max_length=120)

def _sign_state(payload: dict) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    sig = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    return f"{body}.{sig}"

def _verify_state(state: str) -> dict:
    try:
        body, sig = state.rsplit(".", 1)
    except ValueError as exc:
        raise HTTPException(400, "Invalid OAuth state.") from exc
    expected = hmac.new(_secret(), body.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise HTTPException(400, "Invalid OAuth state.")
    payload = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
    if int(payload.get("exp", 0)) < int(time.time()):
        raise HTTPException(400, "OAuth sign-in expired. Start again from Connected tools.")
    return payload

def _redirect_uri(request: Request, kind: str) -> str:
    base = settings.public_base_url or str(request.base_url).rstrip("/")
    return f"{base}/v1/tool-connections/oauth/{kind}/callback"


_OAUTH_PROBE_CACHE: dict[str, tuple[float, dict]] = {}


def oauth_diagnose(kind: str, request: Request | None = None) -> dict:
    """Probe provider config without a user code or any secret exposure.

    GitHub answers a dummy-code exchange with bad_verification_code when
    client_id/secret are correct, and incorrect_client_credentials when
    the server secret is wrong/mismatched (the CEO's live failure:
    catalog said available, every connect died at token exchange).
    Cached 5 minutes; never returns secret values.
    """
    config = oauth_config(kind)
    if not config:
        provider = OAUTH_PROVIDERS.get(kind, {})
        id_present = bool(os.getenv(provider.get("client_id_env", ""), "").strip().strip('"').strip("'").strip())
        secret_present = bool(os.getenv(provider.get("client_secret_env", ""), "").strip().strip('"').strip("'").strip())
        missing = [name for name, present in
                   ((provider.get("client_id_env"), id_present),
                    (provider.get("client_secret_env"), secret_present)) if not present]
        return {"kind": kind, "configured": False, "config_ok": False,
                "client_id_present": id_present,
                "client_secret_present": secret_present,
                "reason": ("One-click sign-in is not configured yet: "
                           + ", ".join(m for m in missing if m)
                           + " missing or empty in the API (oae) runtime. "
                           "After setting it, a fresh deploy from main is "
                           "required; redeploying an older deployment does "
                           "not pick up new environment variables.")}
    cached = _OAUTH_PROBE_CACHE.get(kind)
    if cached and time.time() - cached[0] < 300:
        return dict(cached[1])
    result = {"kind": kind, "configured": True, "config_ok": None,
              "reason": "Could not verify provider configuration."}
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(
                config["token_url"],
                data={"client_id": config["client_id"],
                      "client_secret": config["client_secret"],
                      "code": "oae-config-probe-invalid-code",
                      "redirect_uri": _redirect_uri(request, kind) if request else "",
                      "grant_type": "authorization_code"},
                headers={"Accept": "application/json", "User-Agent": "oae-core"})
        payload = response.json() if response.content else {}
        error = str(payload.get("error") or "")
        if error in {"bad_verification_code", "invalid_grant"}:
            result = {"kind": kind, "configured": True, "config_ok": True,
                      "reason": "Provider credentials accepted; waiting for user sign-in."}
        elif error in {"incorrect_client_credentials", "invalid_client"}:
            result = {"kind": kind, "configured": True, "config_ok": False,
                      "reason": (f"OAE's {kind.title()} app secret on the server is incorrect. "
                                 f"The operator must generate a fresh secret in the {kind.title()} "
                                 f"OAuth app and update {OAUTH_PROVIDERS[kind]['client_secret_env']} "
                                 "in the Enzonic oae project, then ship a fresh deploy from main. "
                                 "Token connect works today.")}
        elif error:
            result["reason"] = f"Provider probe returned: {error}"
    except Exception as exc:  # probe must never break connect flow
        result["reason"] = f"Provider probe unreachable ({type(exc).__name__})."
    _OAUTH_PROBE_CACHE[kind] = (time.time(), dict(result))
    return result


@router.get("/v1/tool-connections/oauth/{kind}/diagnose")
def oauth_diagnose_route(kind: str, request: Request,
                         principal: TenantPrincipal = Depends(require_principal)):
    if kind not in OAUTH_PROVIDERS:
        raise HTTPException(404, "One-click sign-in is not available for this tool.")
    return oauth_diagnose(kind, request)

@router.post("/v1/tool-connections/oauth/{kind}/start")
def oauth_start(kind: str, body: OAuthStart, request: Request,
                principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    config = oauth_config(kind)
    if kind not in OAUTH_PROVIDERS:
        raise HTTPException(404, "One-click sign-in is not available for this tool.")
    if not config:
        raise HTTPException(503, f"One-click {kind} sign-in is not configured yet. "
                            f"Register the OAE OAuth app and set {OAUTH_PROVIDERS[kind]['client_id_env']} / "
                            f"{OAUTH_PROVIDERS[kind]['client_secret_env']}, or connect with a token today.")
    diagnosis = oauth_diagnose(kind, request)
    if diagnosis.get("config_ok") is False:
        raise HTTPException(503, diagnosis["reason"])
    state = _sign_state({"tenant_id": principal.tenant_id, "principal_id": principal.principal_id,
                         "kind": kind, "name": body.name or kind.title(),
                         "nonce": secrets.token_hex(8), "exp": int(time.time()) + 600})
    if kind == "vercel":
        # Documented external installation: Vercel opens our registered
        # redirect URL with code/configurationId/teamId/next/state.
        params = {"state": state, "source": "external"}
    else:
        params = {"client_id": config["client_id"], "redirect_uri": _redirect_uri(request, kind),
                  "state": state, "response_type": "code"}
        if config["scopes"]:
            params["scope"] = " ".join(config["scopes"])
    return {"authorize_url": f"{config['authorize_url']}?{urlencode(params)}",
            "scopes": config["scope_labels"]}

def _connect_error_redirect(kind: str, reason: str) -> RedirectResponse:
    # Browser-facing callback must never strand the user on a raw
    # 502/JSON page (CEO hit exactly that after connecting GitHub):
    # always land back in OAE with a plain-language reason + retry.
    logger.warning("oauth callback failed kind=%s reason=%s", kind, reason)
    return RedirectResponse(
        url=f"/?connect_error={quote(kind)}&reason={quote(reason[:160])}",
        status_code=303)


@router.get("/v1/tool-connections/oauth/{kind}/callback")
def oauth_callback(kind: str, request: Request, code: str = "", state: str = "", error: str = "",
                   error_description: str = "", configurationId: str = "", teamId: str = "",
                   next: str = ""):
    if error:
        return _connect_error_redirect(kind, error_description or error)
    try:
        payload = _verify_state(state)
    except HTTPException as exc:
        return _connect_error_redirect(kind, str(exc.detail))
    if payload.get("kind") != kind or not code:
        return _connect_error_redirect(kind, "Invalid sign-in callback. Please try connecting again.")
    config = oauth_config(kind)
    if not config:
        return _connect_error_redirect(kind, "One-click sign-in is not configured yet.")
    tenant_id = str(payload["tenant_id"])
    form = {"client_id": config["client_id"], "client_secret": config["client_secret"],
            "code": code, "redirect_uri": _redirect_uri(request, kind),
            "grant_type": "authorization_code"}
    # Short timeouts: token exchange + validation run back-to-back in
    # one browser request; 20s+20s could outlive the gateway (502).
    try:
        with httpx.Client(timeout=10.0) as client:
            response = client.post(config["token_url"], data=form,
                                   headers={"Accept": "application/json", "User-Agent": "oae-core"})
    except httpx.HTTPError as exc:
        return _connect_error_redirect(
            kind, f"Could not reach {kind.title()} to finish connecting ({type(exc).__name__}). Please retry.")
    if response.status_code >= 400:
        return _connect_error_redirect(
            kind, f"{kind.title()} token exchange failed (HTTP {response.status_code}). Please retry.")
    try:
        token_payload = response.json()
    except ValueError:
        return _connect_error_redirect(kind, f"{kind.title()} returned an unreadable response. Please retry.")
    token = token_payload.get("access_token")
    if not token:
        # GitHub reports failures as HTTP 200 + error field; a reused
        # single-use code (double callback / refresh) lands here too.
        reason = str(token_payload.get("error_description")
                     or token_payload.get("error") or "no access token returned")
        _ensure_tables()
        with db(tenant_id) as conn:
            existing = conn.execute(
                "SELECT id FROM tool_connections WHERE tenant_id=? AND kind=? "
                "AND auth_method='oauth' AND status='connected'",
                (tenant_id, kind)).fetchone()
        if existing:
            logger.info("oauth callback replay kind=%s already connected", kind)
            return RedirectResponse(url=f"/?connected={kind}", status_code=303)
        if str(token_payload.get("error")) in {"incorrect_client_credentials", "invalid_client"}:
            _OAUTH_PROBE_CACHE.pop(kind, None)
            return _connect_error_redirect(
                kind, f"OAE's {kind.title()} app secret on the server is incorrect — "
                      "the operator must rotate it in the Enzonic oae project. "
                      "Use token connect today.")
        return _connect_error_redirect(kind, f"{kind.title()} sign-in did not complete: {reason}")
    try:
        info = validate_builtin(kind, token)
    except HTTPException as exc:
        return _connect_error_redirect(kind, str(exc.detail))
    except httpx.HTTPError as exc:
        return _connect_error_redirect(
            kind, f"Could not verify the {kind.title()} connection ({type(exc).__name__}). Please retry.")
    _ensure_tables()
    provider_metadata = {}
    if kind == "vercel":
        provider_metadata = {
            "configuration_id": configurationId or str(token_payload.get("installation_id") or ""),
            "team_id": teamId or str(token_payload.get("team_id") or ""),
            "user_id": str(token_payload.get("user_id") or ""),
        }
        provider_metadata = {k: v for k, v in provider_metadata.items() if v}
    base_url = "https://api.github.com" if kind == "github" else "https://api.vercel.com"
    # Reconnecting the same account via OAuth refreshes its row instead of
    # stacking duplicates.
    with db(tenant_id) as conn:
        existing = conn.execute(
            "SELECT id FROM tool_connections WHERE tenant_id=? AND kind=? AND auth_method='oauth' "
            "AND COALESCE(account_label,'')=COALESCE(?,'') ORDER BY created_at DESC",
            (tenant_id, kind, info.get("account_label")),
        ).fetchone()
    if existing:
        connection_id = str(existing[0])
        with db(tenant_id) as conn:
            conn.execute(
                "UPDATE tool_connections SET credential_encrypted=?,status='connected',"
                "scopes=?,last_tested_at=?,last_error=NULL,updated_at=?,provider_metadata=? "
                "WHERE tenant_id=? AND id=?",
                (encrypt_credential(tenant_id, token),
                 json.dumps(info.get("scopes") or OAUTH_PROVIDERS[kind]["scopes"]),
                 _now(), _now(), json.dumps(provider_metadata), tenant_id, connection_id))
    else:
        connection_id = str(uuid4())
        with db(tenant_id) as conn:
            conn.execute(
                "INSERT INTO tool_connections(id,tenant_id,kind,name,base_url,credential_encrypted,status,tools,created_by,created_at,updated_at,auth_method,account_label,scopes,last_tested_at,provider_metadata) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (connection_id, tenant_id, kind, str(payload.get("name") or kind.title()), base_url,
                 encrypt_credential(tenant_id, token), "connected",
                 json.dumps([dict(t) for t in BUILTIN_TOOLS[kind]]), str(payload["principal_id"]),
                 _now(), _now(), "oauth", info.get("account_label"),
                 json.dumps(info.get("scopes") or OAUTH_PROVIDERS[kind]["scopes"]), _now(),
                 json.dumps(provider_metadata)))
    _audit(tenant_id, connection_id, "connection_created_oauth", str(payload["principal_id"]),
           {"kind": kind, "account_label": info.get("account_label")})
    if kind == "vercel" and next:
        parsed_next = urlparse(next)
        if parsed_next.scheme == "https" and parsed_next.netloc in ("vercel.com", "www.vercel.com"):
            return RedirectResponse(url=next, status_code=303)
    return RedirectResponse(url=f"/?connected={kind}", status_code=303)

@router.post("/v1/tool-connections/{connection_id}/disconnect")
def disconnect_connection(connection_id: str, principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    _get_connection(principal.tenant_id, connection_id)
    with db(principal.tenant_id) as conn:
        # Preserve the encrypted credential so Reconnect is one tap and
        # can verify the same credential; Remove (DELETE) is the path
        # that wipes it. Wiping here made MCP reconnect claim
        # "connected" with no credential and no verification.
        conn.execute("UPDATE tool_connections SET status='disconnected',updated_at=? "
                     "WHERE tenant_id=? AND id=?", (_now(), principal.tenant_id, connection_id))
        # Pending write approvals die with the disconnect; reconnecting
        # later must not resurrect a stale approved-in-advance write.
        conn.execute("UPDATE tool_call_approvals SET status='cancelled',decided_at=? "
                     "WHERE tenant_id=? AND connection_id=? AND status='pending'",
                     (_now(), principal.tenant_id, connection_id))
    _audit(principal.tenant_id, connection_id, "connection_disconnected", principal.principal_id, {})
    return _public(_get_connection(principal.tenant_id, connection_id))

class ReconnectCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    credential: str | None = Field(default=None, max_length=4096)


@router.post("/v1/tool-connections/{connection_id}/reconnect")
def reconnect_connection(connection_id: str, body: ReconnectCreate | None = None,
                         principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    connection = _get_connection(principal.tenant_id, connection_id)
    supplied = body.credential if body else None
    credential = supplied or _credential_for(connection, principal.tenant_id)
    if connection["kind"] == "vercel" and not credential:
        raise HTTPException(422, "Vercel needs a token to reconnect. Paste a token from vercel.com/account/tokens.")
    # Verify before claiming connected -- for every kind, MCP included.
    # On failure stay disconnected (Reconnect stays available), record
    # the honest error, and return it as JSON detail.
    try:
        tools, info = _verify_connection(connection, credential)
    except HTTPException as exc:
        with db(principal.tenant_id) as conn:
            conn.execute(
                "UPDATE tool_connections SET status='disconnected',"
                "last_tested_at=?,last_error=?,updated_at=? "
                "WHERE tenant_id=? AND id=?",
                (_now(), str(exc.detail)[:300], _now(),
                 principal.tenant_id, connection_id))
        _audit(principal.tenant_id, connection_id, "connection_reconnect_failed",
               principal.principal_id,
               {"kind": connection["kind"], "error": str(exc.detail)[:300]})
        raise
    encrypted_new = encrypt_credential(principal.tenant_id, supplied) if supplied else None
    with db(principal.tenant_id) as conn:
        conn.execute("UPDATE tool_connections SET status='connected',tools=?,"
                     "credential_encrypted=COALESCE(?,credential_encrypted),"
                     "account_label=COALESCE(?,account_label),scopes=?,"
                     "last_tested_at=?,last_error=NULL,updated_at=? "
                     "WHERE tenant_id=? AND id=?",
                     (json.dumps(tools), encrypted_new, info.get("account_label"),
                      json.dumps(info.get("scopes") or connection.get("scopes") or []),
                      _now(), _now(), principal.tenant_id, connection_id))
    _audit(principal.tenant_id, connection_id, "connection_reconnected", principal.principal_id,
           {"kind": connection["kind"], "tool_count": len(tools)})
    return _public(_get_connection(principal.tenant_id, connection_id))


@router.get("/v1/tool-connection-events")
def list_events(limit: int = Query(default=50, ge=1, le=200),
                principal: TenantPrincipal = Depends(require_principal)):
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        rows = conn.execute(
            "SELECT id,connection_id,event_type,principal_id,detail,created_at "
            "FROM tool_connection_events WHERE tenant_id=? ORDER BY seq DESC LIMIT ?",
            (principal.tenant_id, limit),
        ).fetchall()
    return {"events": [
        {"id": str(r[0]), "connection_id": r[1], "event_type": str(r[2]),
         "principal_id": r[3], "detail": _json(r[4], {}), "created_at": str(r[5])}
        for r in rows
    ]}
