"""OAuth 2.1 authorization server for MCP connectors (Claude / ChatGPT).

Implements the authorization half of the MCP authorization flow so hosted
MCP clients that require OAuth (Claude.ai custom connectors, the ChatGPT
app's custom connectors) can connect to ``POST /mcp``:

- RFC 8414 authorization-server metadata at
  ``GET /.well-known/oauth-authorization-server``;
- RFC 7591 dynamic client registration at ``POST /oauth/register``
  (public clients with PKCE, or confidential clients with a secret);
- authorization-code grant with **mandatory PKCE (S256)** at
  ``GET/POST /oauth/authorize`` -- the consent screen uses the user's signed-in OAE session (or one-click
  workspace creation on this device -- never an API-key paste) and binds the
  grant to that tenant/principal/role;
- ``POST /oauth/token`` (code exchange + refresh-token rotation with
  reuse detection), ``POST /oauth/revoke`` (RFC 7009) and
  ``POST /oauth/introspect`` (RFC 7662).

Security properties: redirect URIs are exact-matched against registration,
codes are single-use and expire in 5 minutes, access tokens live 1 hour,
refresh tokens rotate on every use (presenting a rotated token revokes the
whole family), and every secret (client secret, code, access/refresh
token) is stored only as an HMAC hash -- the same ``hash_key`` used for
API keys. Granted scopes are capped by the consenting principal's role
(viewer -> ``oae:read``, operator -> ``+oae:write``, approver/owner ->
``+oae:approve``) and enforced per MCP tool; existing API keys keep
working unchanged. Every grant decision writes an audit event.

Tables mirror ``migrations/postgres/0105_oauth_server.sql`` and are also
created idempotently here (same pattern as tool connections) so existing
deployments pick them up without a separate migration step. Like
``api_keys`` they carry no row-level security: codes/tokens are looked up
by hash before a tenant is known, and tenant binding is enforced in code.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlencode, urlparse
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from oae.api.auth import TenantPrincipal, hash_key, require_principal
from oae.api.config import settings
from oae.api.db import db
from oae.api.rate_limits import RateLimitExceeded, rate_limiter

router = APIRouter(tags=["oauth"])
logger = logging.getLogger("oae.oauth")
# Hard ceiling for OAuth DB work: never a silent hang. The threadpool
# thread may finish in background, but the client always gets an answer.
_OAUTH_DEADLINE_SECONDS = 25.0
_DB_TIMEOUT_MS = 10000

SCOPES = ("oae:read", "oae:write", "oae:approve")
ROLE_SCOPES: dict[str, frozenset[str]] = {
    "viewer": frozenset({"oae:read"}),
    "operator": frozenset({"oae:read", "oae:write"}),
    "approver": frozenset({"oae:read", "oae:write", "oae:approve"}),
    "owner": frozenset({"oae:read", "oae:write", "oae:approve"}),
}
SCOPE_DESCRIPTIONS = {
    "oae:read": "Read your workspace: repositories, missions, evidence and connected tools.",
    "oae:write": "Create work: register repositories, start missions and call connected tools (writes still need approval).",
    "oae:approve": "Approve or revoke governed authorizations on your behalf.",
}
CODE_TTL_SECONDS = 300
ACCESS_TTL_SECONDS = 3600
REFRESH_TTL_SECONDS = 30 * 24 * 3600
ACCESS_PREFIX = "oae_at_"
REFRESH_PREFIX = "oae_rt_"
_CODE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9\-_~.]{43,128}$")
_CLIENT_ID_RE = re.compile(r"^oae_client_[A-Za-z0-9\-_]{16,64}$")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.isoformat()


def _parse_iso(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def issuer_url(request: Request) -> str:
    """Canonical issuer (never a spoofed Host when PUBLIC_BASE_URL is set)."""
    if settings.public_base_url:
        return settings.public_base_url
    return str(request.base_url).rstrip("/")


# --------------------------------------------------------------------------
# Schema (mirrors migrations/postgres/0105_oauth_server.sql)
# --------------------------------------------------------------------------

_DDL = (
    """CREATE TABLE IF NOT EXISTS oauth_clients (
        id TEXT PRIMARY KEY, secret_hash TEXT, client_name TEXT NOT NULL,
        redirect_uris TEXT NOT NULL, grant_types TEXT NOT NULL,
        token_endpoint_auth_method TEXT NOT NULL, scope TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS oauth_authorization_codes (
        code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
        tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, role TEXT NOT NULL,
        redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL,
        scope TEXT NOT NULL, resource TEXT, expires_at TEXT NOT NULL,
        used_at TEXT, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS oauth_tokens (
        id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
        client_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
        principal_id TEXT NOT NULL, role TEXT NOT NULL, scope TEXT NOT NULL,
        resource TEXT, family_id TEXT NOT NULL, expires_at TEXT NOT NULL,
        revoked_at TEXT, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS oauth_events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT NOT NULL,
        tenant_id TEXT, client_id TEXT, event_type TEXT NOT NULL,
        principal_id TEXT, detail TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS user_sessions (
        id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
        tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, role TEXT NOT NULL,
        expires_at TEXT NOT NULL, revoked_at TEXT, created_at TEXT NOT NULL,
        last_seen_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_user_sessions_tenant ON user_sessions(tenant_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_oauth_tokens_family ON oauth_tokens(family_id)",
    "CREATE INDEX IF NOT EXISTS idx_oauth_tokens_tenant ON oauth_tokens(tenant_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_oauth_events_tenant ON oauth_events(tenant_id, seq DESC)",
)
_POSTGRES_DDL = tuple(
    stmt.replace("seq INTEGER PRIMARY KEY AUTOINCREMENT", "seq BIGSERIAL PRIMARY KEY")
    for stmt in _DDL
)

_ENSURE_LOCK = threading.Lock()
_ENSURED: set[str] = set()


def ensure_oauth_tables() -> None:
    backend = settings.database_backend
    key = f"{backend}:{settings.resolved_database_url}"
    with _ENSURE_LOCK:
        if key in _ENSURED:
            return
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            if backend == "postgres":
                exists = conn.execute(
                    "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema = current_schema() "
                    "AND table_name IN ('oauth_clients','user_sessions')"
                ).fetchone()
                if not exists or exists[0] < 2:
                    conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended('oae:oauth-server', 0))"
                    )
                    for statement in _POSTGRES_DDL:
                        conn.execute(statement)
            else:
                for statement in _DDL:
                    conn.execute(statement)
        _ENSURED.add(key)


def _audit(tenant_id, client_id, event_type, principal_id, detail: dict) -> None:
    try:
        ensure_oauth_tables()
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            conn.execute(
                "INSERT INTO oauth_events(id,tenant_id,client_id,event_type,principal_id,detail,created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (str(uuid4()), tenant_id, client_id, event_type, principal_id,
                 json.dumps(detail)[:2000], _iso(_now())),
            )
    except Exception:  # audit must never break the grant flow
        pass


def _rate_limit(request: Request, scope: str, limit: int, conn=None) -> JSONResponse | None:
    subject = request.client.host if request.client else "unknown"
    try:
        rate_limiter.enforce(scope=scope, subject=subject, limit=limit, conn=conn)
    except RateLimitExceeded:
        return JSONResponse(
            status_code=429,
            content={"error": "temporarily_unavailable",
                     "error_description": "Too many requests. Retry shortly."},
            headers={"Retry-After": "60"},
        )
    return None

SESSION_COOKIE = "oae_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600

def create_user_session(conn, *, tenant_id: str, principal_id: str, role: str) -> str:
    """Create a signed-in browser session; only its HMAC hash is stored."""
    token = "oae_sess_" + secrets.token_urlsafe(32)
    now = _now()
    conn.execute(
        "INSERT INTO user_sessions(id,token_hash,tenant_id,principal_id,role,"
        "expires_at,revoked_at,created_at,last_seen_at) VALUES(?,?,?,?,?,?,NULL,?,?)",
        (str(uuid4()), hash_key(token), tenant_id, principal_id, role,
         _iso(now + timedelta(seconds=SESSION_TTL_SECONDS)), _iso(now), _iso(now)),
    )
    return token

def session_principal(request: Request, conn) -> TenantPrincipal | None:
    token = request.cookies.get(SESSION_COOKIE, "")
    if not token or len(token) > 256:
        return None
    row = conn.execute(
        "SELECT id,tenant_id,principal_id,role,expires_at FROM user_sessions "
        "WHERE token_hash=? AND revoked_at IS NULL", (hash_key(token),),
    ).fetchone()
    if not row or _parse_iso(row[4]) <= _now():
        return None
    return TenantPrincipal(tenant_id=row[1], key_id=row[0], principal_id=row[2],
                           role=row[3], scopes=None, auth_method="session")

def set_session_cookie(response, token: str, request: Request | None = None) -> None:
    secure = True
    if request is not None:
        proto = request.headers.get("x-forwarded-proto", request.url.scheme)
        secure = proto == "https"
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL_SECONDS,
                        httponly=True, secure=secure, samesite="lax", path="/")

@router.post("/v1/session", include_in_schema=False)
def start_session(request: Request):
    """Exchange a workspace key already held by this browser for a session
    cookie, so future consent screens are one click. Key via header only."""
    ensure_oauth_tables()
    with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
        principal = require_principal(request.headers.get("authorization"), _conn=conn)
        if principal.scopes is not None:
            raise HTTPException(status_code=403, detail="Workspace key required.")
        token = create_user_session(conn, tenant_id=principal.tenant_id,
                                    principal_id=principal.principal_id, role=principal.role)
    response = JSONResponse({"signed_in": True, "tenant_id": principal.tenant_id})
    set_session_cookie(response, token, request)
    return response

@router.delete("/v1/session", include_in_schema=False)
def end_session(request: Request):
    ensure_oauth_tables()
    token = request.cookies.get(SESSION_COOKIE, "")
    if token:
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            conn.execute("UPDATE user_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                         (_iso(_now()), hash_key(token)))
    response = JSONResponse({"signed_in": False})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


def _error(status: int, error: str, description: str) -> JSONResponse:
    return JSONResponse(
        status_code=status,
        content={"error": error, "error_description": description},
        headers={"Cache-Control": "no-store"},
    )


# --------------------------------------------------------------------------
# Clients
# --------------------------------------------------------------------------

def _load_client(client_id: str, conn=None) -> dict[str, Any] | None:
    if not client_id or len(client_id) > 128:
        return None
    if conn is not None:
        row = conn.execute(
            "SELECT id,secret_hash,client_name,redirect_uris,grant_types,"
            "token_endpoint_auth_method,scope,created_at FROM oauth_clients WHERE id=?",
            (client_id,),
        ).fetchone()
    else:
        ensure_oauth_tables()
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as owned:
            row = owned.execute(
                "SELECT id,secret_hash,client_name,redirect_uris,grant_types,"
                "token_endpoint_auth_method,scope,created_at FROM oauth_clients WHERE id=?",
                (client_id,),
            ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "secret_hash": row[1], "client_name": row[2],
        "redirect_uris": json.loads(row[3]), "grant_types": json.loads(row[4]),
        "token_endpoint_auth_method": row[5], "scope": row[6], "created_at": row[7],
    }


def _valid_redirect_uri(uri: Any) -> bool:
    if not isinstance(uri, str) or not (8 <= len(uri) <= 2048):
        return False
    parsed = urlparse(uri)
    if parsed.fragment or parsed.username or parsed.password or not parsed.hostname:
        return False
    if parsed.scheme == "https":
        return True
    # Loopback http is the native-app exception (RFC 8252); nothing else.
    return parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1")


def _parse_scopes(raw: str | None) -> list[str] | None:
    """Return requested scopes, or None when an unknown scope is present."""
    if raw is None or not raw.strip():
        return []
    requested = raw.split()
    if any(scope not in SCOPES for scope in requested):
        return None
    return [scope for scope in SCOPES if scope in requested]


@router.post("/oauth/register", summary="Dynamic client registration (RFC 7591)", status_code=201)
async def register_client(request: Request) -> JSONResponse:
    # Parse the body on the event loop, then run every blocking database
    # call in the threadpool: sync DB work inside an async handler stalls
    # the whole serverless instance (consent POSTs queued behind each
    # other for 60-120s in production).
    try:
        body = await request.json()
    except Exception:
        return _error(400, "invalid_client_metadata", "Request body must be JSON.")
    try:
        return await asyncio.wait_for(
            run_in_threadpool(_register_client_sync, request, body),
            timeout=_OAUTH_DEADLINE_SECONDS)
    except TimeoutError:
        logger.error("oauth_register_deadline_exceeded")
        return _error(503, "temporarily_unavailable",
                      "OAE took too long to answer. Retry shortly.")


def _register_client_sync(request: Request, body: Any) -> JSONResponse:
    limited = _rate_limit(request, "oauth-register", 20)
    if limited:
        return limited
    if not isinstance(body, dict):
        return _error(400, "invalid_client_metadata", "Request body must be a JSON object.")

    redirect_uris = body.get("redirect_uris")
    if (
        not isinstance(redirect_uris, list) or not redirect_uris or len(redirect_uris) > 10
        or not all(_valid_redirect_uri(uri) for uri in redirect_uris)
    ):
        return _error(
            400, "invalid_redirect_uri",
            "redirect_uris must be 1-10 https URIs (http only for loopback), without fragments.",
        )
    grant_types = body.get("grant_types") or ["authorization_code", "refresh_token"]
    if (
        not isinstance(grant_types, list)
        or not set(grant_types) <= {"authorization_code", "refresh_token"}
        or "authorization_code" not in grant_types
    ):
        return _error(400, "invalid_client_metadata",
                      "grant_types must include authorization_code and may include refresh_token.")
    response_types = body.get("response_types") or ["code"]
    if response_types != ["code"]:
        return _error(400, "invalid_client_metadata", "Only response_type code is supported.")
    auth_method = body.get("token_endpoint_auth_method") or "none"
    if auth_method not in ("none", "client_secret_post", "client_secret_basic"):
        return _error(400, "invalid_client_metadata",
                      "token_endpoint_auth_method must be none, client_secret_post or client_secret_basic.")
    scopes = _parse_scopes(body.get("scope") if isinstance(body.get("scope"), str) else None)
    if scopes is None:
        return _error(400, "invalid_client_metadata", f"scope must be a subset of {' '.join(SCOPES)}.")
    client_name = str(body.get("client_name") or "MCP client").strip()[:120] or "MCP client"

    client_id = "oae_client_" + secrets.token_urlsafe(18)
    secret = None
    secret_hash = None
    if auth_method != "none":
        secret = "oae_cs_" + secrets.token_urlsafe(32)
        secret_hash = hash_key(secret)
    ensure_oauth_tables()
    with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
        conn.execute(
            "INSERT INTO oauth_clients(id,secret_hash,client_name,redirect_uris,grant_types,"
            "token_endpoint_auth_method,scope,created_at) VALUES(?,?,?,?,?,?,?,?)",
            (client_id, secret_hash, client_name, json.dumps(redirect_uris),
             json.dumps(grant_types), auth_method, " ".join(scopes), _iso(_now())),
        )
    _audit(None, client_id, "client_registered", None,
           {"client_name": client_name, "auth_method": auth_method})
    response: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": int(_now().timestamp()),
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "grant_types": grant_types,
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "scope": " ".join(scopes),
    }
    if secret:
        response["client_secret"] = secret
        response["client_secret_expires_at"] = 0
    return JSONResponse(status_code=201, content=response,
                        headers={"Cache-Control": "no-store"})


def _authenticate_client(request: Request, form: dict[str, str]) -> dict[str, Any] | JSONResponse:
    """Resolve + authenticate the client for token/revoke/introspect calls."""
    client_id = form.get("client_id") or ""
    client_secret = form.get("client_secret") or ""
    authorization = request.headers.get("authorization", "")
    if authorization.lower().startswith("basic "):
        try:
            decoded = base64.b64decode(authorization[6:]).decode("utf-8")
            basic_id, _, basic_secret = decoded.partition(":")
        except Exception:
            return _error(401, "invalid_client", "Malformed client credentials.")
        if client_id and client_id != basic_id:
            return _error(400, "invalid_request", "Multiple client authentication methods.")
        client_id, client_secret = basic_id, basic_secret
    client = _load_client(client_id)
    if client is None:
        return _error(401, "invalid_client", "Unknown client.")
    if client["token_endpoint_auth_method"] == "none":
        if client_secret:
            return _error(401, "invalid_client", "Public clients must not send a secret.")
        return client
    if not client_secret or not client["secret_hash"] or not hmac.compare_digest(
        hash_key(client_secret), client["secret_hash"]
    ):
        return _error(401, "invalid_client", "Client authentication failed.")
    return client


# --------------------------------------------------------------------------
# Authorization endpoint + consent screen
# --------------------------------------------------------------------------


def _consent_csp(redirect_uri: str = "") -> str:
    """CSP for consent page + its redirect response.

    form-action MUST include the registered client's redirect origin:
    browsers enforce form-action across the POST redirect chain, so
    form-action 'self' silently blocks the 302 back to Claude/ChatGPT
    (page stuck on "Connecting...", server logs oauth_consent_ok, curl
    works). Only the exact-matched registered redirect origin is added.
    """
    form_action = "'self'"
    parsed = urlparse(redirect_uri)
    if parsed.scheme in {"https", "http"} and parsed.netloc:
        form_action += f" {parsed.scheme}://{parsed.netloc}"
    return (
        "default-src 'none'; object-src 'none'; base-uri 'none'; "
        f"frame-ancestors 'none'; form-action {form_action}; "
        "style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'"
    )


def _validate_authorize_params(params: dict[str, str], issuer: str, conn=None):
    """Return (client, scopes, error_response). Errors that cannot safely
    redirect (unknown client / unregistered redirect_uri) render a page;
    the rest redirect back with error + state per RFC 6749 §4.1.2.1."""
    client = _load_client(params.get("client_id", ""), conn=conn)
    if client is None:
        return None, [], _consent_page(
            title="Unknown client",
            error="This connection request names a client OAE does not know. "
                  "Start again from Claude or ChatGPT.",
        )
    redirect_uri = params.get("redirect_uri", "")
    if redirect_uri not in client["redirect_uris"]:
        return None, [], _consent_page(
            title="Redirect not registered",
            error="The redirect address in this request is not registered for "
                  f"{client['client_name']}. Nothing was shared.",
        )
    state = params.get("state", "")

    def redirect_error(error: str, description: str) -> RedirectResponse:
        query = {"error": error, "error_description": description}
        if state:
            query["state"] = state
        separator = "&" if "?" in redirect_uri else "?"
        return RedirectResponse(
            url=f"{redirect_uri}{separator}{urlencode(query)}",
            status_code=302,
            headers={"Content-Security-Policy": _consent_csp(redirect_uri)})

    if params.get("response_type") != "code":
        return None, [], redirect_error("unsupported_response_type",
                                        "Only response_type=code is supported.")
    challenge = params.get("code_challenge", "")
    if params.get("code_challenge_method") != "S256" or not _CODE_CHALLENGE_RE.match(challenge):
        return None, [], redirect_error(
            "invalid_request", "PKCE with code_challenge_method=S256 is required.")
    scopes = _parse_scopes(params.get("scope"))
    if scopes is None:
        return None, [], redirect_error("invalid_scope",
                                        f"scope must be a subset of {' '.join(SCOPES)}.")
    if not scopes:
        scopes = _parse_scopes(client["scope"]) or ["oae:read"]
    resource = params.get("resource", "")
    if resource and resource.rstrip("/") != f"{issuer}/mcp":
        return None, [], redirect_error("invalid_target",
                                        f"resource must be {issuer}/mcp.")
    return client, scopes, None


def _consent_page(*, title: str, client: dict | None = None, scopes: list[str] | None = None,
                  params: dict[str, str] | None = None, error: str | None = None,
                  signed_in: bool = False) -> HTMLResponse:
    scope_items = "".join(
        f'<li><strong>{html.escape(scope)}</strong>'
        f'<span>{html.escape(SCOPE_DESCRIPTIONS[scope])}</span></li>'
        for scope in (scopes or [])
    )
    hidden = "".join(
        f'<input type="hidden" name="{html.escape(name)}" value="{html.escape(params.get(name, ""), quote=True)}">'
        for name in ("client_id", "redirect_uri", "response_type", "scope", "state",
                     "code_challenge", "code_challenge_method", "resource")
    ) if params else ""
    error_block = f'<p class="error" role="alert">{html.escape(error)}</p>' if error else ""
    form = ""
    if client is not None and params is not None:
        status_line = (
            "<p class=\"hint signed\">✓ Signed in to your OAE workspace on this device.</p>"
            if signed_in else
            "<p class=\"hint\" id=\"device-status\">One click — no API key or secret to paste. "
            "If this device has no OAE workspace yet, we create one for you.</p>"
        )
        form = f"""
        <form method="post" action="/oauth/authorize" id="consent-form" data-signed-in="{str(signed_in).lower()}">
          {hidden}
          <input type="hidden" name="api_key" id="api_key" value="">
          {status_line}
          <p class="hint">{html.escape(client['client_name'])} receives a short-lived token
          for the access above — never your workspace key or any secret.</p>
          <div class="actions">
            <button type="submit" name="decision" value="deny" class="ghost">Not now</button>
            <button type="submit" name="decision" value="approve" class="primary" id="connect-btn">Connect</button>
          </div>
          <details class="alt"><summary>Use a different workspace</summary>
            <label for="alt_key">Workspace API key (optional)</label>
            <input id="alt_key" type="password" autocomplete="off" autocapitalize="none"
                   spellcheck="false" placeholder="Only if connecting an existing workspace">
          </details>
        </form>"""
    body = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)} · OAE</title>
<style>
  *{{box-sizing:border-box}} body{{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
  background:#faf7f0;color:#14342b;min-height:100dvh;display:grid;place-items:center;padding:20px}}
  main{{width:100%;max-width:440px;background:#fff;border:1px solid #e7dfcf;border-radius:20px;
  padding:28px 24px;box-shadow:0 18px 50px rgba(20,52,43,.10)}}
  .mark{{width:44px;height:44px;border-radius:12px;background:#14342b;color:#c9a227;
  display:grid;place-items:center;font-weight:800;letter-spacing:.04em;margin-bottom:16px}}
  h1{{font-size:1.35rem;line-height:1.25;margin:0 0 8px}} p{{line-height:1.55;color:#41544c}}
  ul{{list-style:none;padding:0;margin:18px 0;display:grid;gap:10px}}
  li{{background:#faf7f0;border:1px solid #eee5d2;border-radius:14px;padding:12px 14px}}
  li strong{{display:block;font-size:.95rem}} li span{{font-size:.9rem;color:#41544c;line-height:1.45}}
  label{{display:block;font-weight:650;margin:18px 0 8px}}
  input[type=password]{{width:100%;min-height:48px;font-size:16px;padding:12px 14px;
  border:1.5px solid #cfc4a8;border-radius:12px;background:#fff;color:#14342b}}
  input[type=password]:focus{{outline:3px solid rgba(201,162,39,.45);border-color:#c9a227}}
  .hint{{font-size:.88rem}} .error{{background:#fdf0ec;border:1px solid #f0c4b4;color:#8a3b21;
  border-radius:12px;padding:12px 14px}}
  .actions{{display:flex;gap:12px;margin-top:20px}}
  button{{flex:1;min-height:50px;font-size:1rem;font-weight:700;border-radius:999px;cursor:pointer}}
  .primary{{background:#14342b;color:#fff;border:2px solid #14342b}}
  .ghost{{background:transparent;color:#14342b;border:2px solid #cfc4a8}}
  .signed{{color:#1c6b4a;font-weight:650}} details.alt{{margin-top:16px}} summary{{cursor:pointer;color:#41544c;font-size:.9rem}}
  footer{{margin-top:20px;font-size:.82rem;color:#7a8a82;text-align:center}}
</style></head><body><main>
  <div class="mark" aria-hidden="true">OAE</div>
  <h1>{html.escape(title)}</h1>
  {error_block}
  {f'<p><strong>{html.escape(client["client_name"])}</strong> is asking to work with your OAE workspace:</p><ul>{scope_items}</ul>' if client else ''}
  {form}
  <footer>Open Autonomous Engineer · governed engineering, human approval</footer>
</main>
<script>
  // One submission only: repeated Connect clicks queued duplicate consent
  // POSTs behind each other and made the hang worse. Show progress instead.
  const consentForm = document.getElementById("consent-form");
  let prepared = false;
  consentForm?.addEventListener("submit", async (event) => {{
    const chosen0 = event.submitter;
    if (!prepared && chosen0 && chosen0.value === "approve"
        && consentForm.dataset.signedIn !== "true") {{
      event.preventDefault();
      const btn = document.getElementById("connect-btn");
      btn.disabled = true; btn.textContent = "Connecting…";
      try {{
        let key = (document.getElementById("alt_key")?.value || "").trim()
          || window.localStorage.getItem("oae.api_key") || "";
        if (!key) {{
          const res = await fetch("/v1/tenants", {{method: "POST",
            headers: {{"Content-Type": "application/json"}},
            body: JSON.stringify({{name: "My OAE workspace"}})}});
          const data = await res.json().catch(() => ({{}}));
          if (!res.ok || !data.api_key) throw new Error(data.detail || "Could not create your workspace. Try again.");
          key = data.api_key;
          window.localStorage.setItem("oae.api_key", key);
        }}
        document.getElementById("api_key").value = key;
        prepared = true;
        btn.disabled = false;
        consentForm.requestSubmit(btn);
      }} catch (err) {{
        btn.disabled = false; btn.textContent = "Connect";
        const status = document.getElementById("device-status");
        if (status) status.textContent = err.message;
      }}
      return;
    }}
    const buttons = event.currentTarget.querySelectorAll("button[type=submit]");
    const chosen = event.submitter;
    if (chosen) {{
      // Preserve the decision explicitly: disabling the submitter can
      // drop its value from the submitted form data in some browsers.
      const hidden = document.createElement("input");
      hidden.type = "hidden"; hidden.name = "decision"; hidden.value = chosen.value;
      event.currentTarget.appendChild(hidden);
    }}
    buttons.forEach((button) => {{ button.disabled = true; }});
    if (chosen && chosen.value === "approve") chosen.textContent = "Connecting…";
  }});
</script>
</body></html>"""
    return HTMLResponse(content=body, headers={
        "Cache-Control": "no-store",
        "Content-Security-Policy": _consent_csp(
            (params or {}).get("redirect_uri", "")),
    })


@router.get("/oauth/authorize", summary="Authorization endpoint with consent screen",
            include_in_schema=False)
def authorize(request: Request):
    limited = _rate_limit(request, "oauth-authorize", 60)
    if limited:
        return limited
    params = dict(request.query_params)
    client, scopes, error = _validate_authorize_params(params, issuer_url(request))
    if error is not None:
        return error
    signed_in = False
    try:
        ensure_oauth_tables()
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            signed_in = session_principal(request, conn) is not None
    except Exception:
        signed_in = False
    return _consent_page(
        title=f"Connect {client['client_name']} to OAE?",
        client=client, scopes=scopes, params=params, signed_in=signed_in,
    )


@router.post("/oauth/authorize", include_in_schema=False)
async def authorize_decision(request: Request):
    form = {key: str(value) for key, value in (await request.form()).items()}
    try:
        return await asyncio.wait_for(
            run_in_threadpool(_authorize_decision_sync, request, form),
            timeout=_OAUTH_DEADLINE_SECONDS,
        )
    except TimeoutError:
        logger.error("oauth_consent_deadline_exceeded")
        return _consent_page(
            title="Connection timed out",
            error="OAE took too long to answer. Nothing was shared — "
                  "please try Connect again.",
        )


def _authorize_decision_sync(request: Request, form: dict[str, str]):
    started = time.monotonic()
    stage = "ensure_tables"
    try:
        ensure_oauth_tables()
        params = {name: form.get(name, "") for name in
                  ("client_id", "redirect_uri", "response_type", "scope", "state",
                   "code_challenge", "code_challenge_method", "resource")}
        # ONE pooled checkout / transaction for the whole decision:
        # rate-limit + client load + key auth + code + audit. The old
        # path made ~5 sequential checkouts (each with pool check +
        # commit round-trips through the transaction pooler, ~0.5s
        # apiece live); under retry storms threadpool threads queued
        # on the 10-connection pool and consent appeared to hang.
        stage = "db_transaction"
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            limited = _rate_limit(request, "oauth-authorize", 60, conn=conn)
            if limited:
                return limited
            client, scopes, error = _validate_authorize_params(
                params, issuer_url(request), conn=conn)
            if error is not None:
                return error
            redirect_uri = params["redirect_uri"]
            separator = "&" if "?" in redirect_uri else "?"

            def redirect_with(query: dict[str, str]) -> RedirectResponse:
                if params["state"]:
                    query["state"] = params["state"]
                return RedirectResponse(
                    url=f"{redirect_uri}{separator}{urlencode(query)}",
                    status_code=302,
                    headers={"Content-Security-Policy":
                             _consent_csp(redirect_uri)})

            if form.get("decision") != "approve":
                conn.execute(
                    "INSERT INTO oauth_events(id,tenant_id,client_id,event_type,"
                    "principal_id,detail,created_at) VALUES(?,?,?,?,?,?,?)",
                    (str(uuid4()), None, client["id"], "authorization_denied",
                     None, json.dumps({"scope": " ".join(scopes)})[:2000],
                     _iso(_now())),
                )
                return redirect_with(
                    {"error": "access_denied",
                     "error_description": "The user declined the connection."})
            stage = "authenticate"
            principal = session_principal(request, conn)
            new_session_token = None
            if principal is None:
                try:
                    principal = require_principal(
                        f"Bearer {form.get('api_key', '').strip()}", _conn=conn)
                except HTTPException:
                    return _consent_page(
                        title=f"Connect {client['client_name']} to OAE?",
                        client=client, scopes=scopes, params=params,
                        error="We could not sign this device in. Tap Connect "
                              "to try again — nothing was shared.",
                    )
                if principal.scopes is None:
                    new_session_token = create_user_session(
                        conn, tenant_id=principal.tenant_id,
                        principal_id=principal.principal_id, role=principal.role)
            if principal.scopes is not None:
                return _consent_page(
                    title=f"Connect {client['client_name']} to OAE?",
                    client=client, scopes=scopes, params=params,
                    error="That token cannot approve connections. Tap Connect to sign in on this device.",
                )
            allowed = ROLE_SCOPES.get(principal.role, frozenset())
            if not set(scopes) <= allowed:
                return _consent_page(
                    title=f"Connect {client['client_name']} to OAE?",
                    client=client, scopes=scopes, params=params,
                    error=f"Your {principal.role} role cannot grant "
                          f"{' '.join(sorted(set(scopes) - allowed))}. "
                          "Reconnect asking for less access.",
                )
            stage = "issue_code"
            code = "oae_code_" + secrets.token_urlsafe(32)
            conn.execute(
                "INSERT INTO oauth_authorization_codes(code_hash,client_id,"
                "tenant_id,principal_id,role,redirect_uri,code_challenge,"
                "scope,resource,expires_at,used_at,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,NULL,?)",
                (hash_key(code), client["id"], principal.tenant_id,
                 principal.principal_id, principal.role, redirect_uri,
                 params["code_challenge"], " ".join(scopes),
                 params["resource"] or None,
                 _iso(_now() + timedelta(seconds=CODE_TTL_SECONDS)),
                 _iso(_now())),
            )
            conn.execute(
                "INSERT INTO oauth_events(id,tenant_id,client_id,event_type,"
                "principal_id,detail,created_at) VALUES(?,?,?,?,?,?,?)",
                (str(uuid4()), principal.tenant_id, client["id"],
                 "authorization_granted", principal.principal_id,
                 json.dumps({"scope": " ".join(scopes),
                             "role": principal.role})[:2000], _iso(_now())),
            )
            result = redirect_with({"code": code})
            if new_session_token:
                set_session_cookie(result, new_session_token, request)
        logger.info("oauth_consent_ok duration_ms=%d",
                    int((time.monotonic() - started) * 1000))
        return result
    except Exception:
        logger.exception(
            "oauth_consent_failed stage=%s duration_ms=%d", stage,
            int((time.monotonic() - started) * 1000))
        raise


# --------------------------------------------------------------------------
# Tokens
# --------------------------------------------------------------------------

def _issue_tokens(*, client_id: str, tenant_id: str, principal_id: str, role: str,
                  scope: str, resource: str | None, family_id: str | None = None,
                  include_refresh: bool = True) -> dict[str, Any]:
    access = ACCESS_PREFIX + secrets.token_urlsafe(32)
    refresh = REFRESH_PREFIX + secrets.token_urlsafe(32) if include_refresh else None
    family = family_id or str(uuid4())
    now = _now()
    ensure_oauth_tables()
    with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
        conn.execute(
            "INSERT INTO oauth_tokens(id,token_hash,kind,client_id,tenant_id,principal_id,role,"
            "scope,resource,family_id,expires_at,revoked_at,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
            (str(uuid4()), hash_key(access), "access", client_id, tenant_id, principal_id,
             role, scope, resource, family,
             _iso(now + timedelta(seconds=ACCESS_TTL_SECONDS)), _iso(now)),
        )
        if refresh:
            conn.execute(
                "INSERT INTO oauth_tokens(id,token_hash,kind,client_id,tenant_id,principal_id,role,"
                "scope,resource,family_id,expires_at,revoked_at,created_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?)",
                (str(uuid4()), hash_key(refresh), "refresh", client_id, tenant_id, principal_id,
                 role, scope, resource, family,
                 _iso(now + timedelta(seconds=REFRESH_TTL_SECONDS)), _iso(now)),
            )
    response: dict[str, Any] = {
        "access_token": access,
        "token_type": "Bearer",
        "expires_in": ACCESS_TTL_SECONDS,
        "scope": scope,
    }
    if refresh:
        response["refresh_token"] = refresh
    return response


def _load_token(raw: str) -> dict[str, Any] | None:
    if not raw or len(raw) > 256:
        return None
    ensure_oauth_tables()
    with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
        row = conn.execute(
            "SELECT id,kind,client_id,tenant_id,principal_id,role,scope,resource,family_id,"
            "expires_at,revoked_at FROM oauth_tokens WHERE token_hash=?",
            (hash_key(raw),),
        ).fetchone()
    if not row:
        return None
    keys = ("id", "kind", "client_id", "tenant_id", "principal_id", "role", "scope",
            "resource", "family_id", "expires_at", "revoked_at")
    return dict(zip(keys, row))


def authenticate_oauth_token(raw: str) -> TenantPrincipal | None:
    """Resolve an OAuth access token to its bound principal, or None."""
    if not raw.startswith(ACCESS_PREFIX):
        return None
    token = _load_token(raw)
    if (
        token is None or token["kind"] != "access" or token["revoked_at"]
        or _parse_iso(token["expires_at"]) <= _now()
        or token["role"] not in ROLE_SCOPES
    ):
        return None
    return TenantPrincipal(
        tenant_id=token["tenant_id"],
        key_id=token["id"],
        principal_id=token["principal_id"],
        role=token["role"],
        scopes=frozenset(token["scope"].split()),
        auth_method="oauth",
    )


def _revoke_family(family_id: str) -> None:
    with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
        conn.execute(
            "UPDATE oauth_tokens SET revoked_at=? WHERE family_id=? AND revoked_at IS NULL",
            (_iso(_now()), family_id),
        )


async def _form(request: Request) -> dict[str, str]:
    content_type = request.headers.get("content-type", "")
    if "application/json" in content_type:
        try:
            body = await request.json()
        except Exception:
            return {}
        return {key: str(value) for key, value in body.items()} if isinstance(body, dict) else {}
    return {key: str(value) for key, value in (await request.form()).items()}


@router.post("/oauth/token", summary="Token endpoint (code exchange + refresh rotation)")
async def token_endpoint(request: Request) -> JSONResponse:
    form = await _form(request)
    try:
        return await asyncio.wait_for(
            run_in_threadpool(_token_endpoint_sync, request, form),
            timeout=_OAUTH_DEADLINE_SECONDS)
    except TimeoutError:
        logger.error("oauth_token_endpoint_deadline_exceeded")
        return _error(503, "temporarily_unavailable",
                      "OAE took too long to answer. Retry shortly.")


def _token_endpoint_sync(request: Request, form: dict[str, str]) -> JSONResponse:
    limited = _rate_limit(request, "oauth-token", 60)
    if limited:
        return limited
    client = _authenticate_client(request, form)
    if isinstance(client, JSONResponse):
        return client
    grant_type = form.get("grant_type", "")

    if grant_type == "authorization_code":
        code = form.get("code", "")
        verifier = form.get("code_verifier", "")
        if not code or not (43 <= len(verifier) <= 128):
            return _error(400, "invalid_request", "code and a valid code_verifier are required.")
        ensure_oauth_tables()
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            row = conn.execute(
                "SELECT client_id,tenant_id,principal_id,role,redirect_uri,code_challenge,"
                "scope,resource,expires_at,used_at FROM oauth_authorization_codes "
                "WHERE code_hash=?",
                (hash_key(code),),
            ).fetchone()
        if row is None:
            return _error(400, "invalid_grant", "Authorization code is not recognised.")
        (code_client, tenant_id, principal_id, role, redirect_uri, challenge,
         scope, resource, expires_at, used_at) = row
        if code_client != client["id"]:
            return _error(400, "invalid_grant", "Code was issued to a different client.")
        if form.get("redirect_uri", "") != redirect_uri:
            return _error(400, "invalid_grant", "redirect_uri does not match the authorization request.")
        expected = base64.urlsafe_b64encode(
            hashlib.sha256(verifier.encode("ascii", "ignore")).digest()
        ).rstrip(b"=").decode()
        if not hmac.compare_digest(expected, challenge):
            return _error(400, "invalid_grant", "PKCE verification failed.")
        if used_at or _parse_iso(expires_at) <= _now():
            return _error(400, "invalid_grant", "Authorization code expired or already used.")
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            claimed = conn.execute(
                "UPDATE oauth_authorization_codes SET used_at=? WHERE code_hash=? AND used_at IS NULL",
                (_iso(_now()), hash_key(code)),
            ).rowcount
        if claimed != 1:  # lost a race: single-use enforced atomically
            return _error(400, "invalid_grant", "Authorization code already used.")
        tokens = _issue_tokens(
            client_id=client["id"], tenant_id=tenant_id, principal_id=principal_id,
            role=role, scope=scope, resource=resource,
            include_refresh="refresh_token" in client["grant_types"],
        )
        _audit(tenant_id, client["id"], "token_issued", principal_id, {"scope": scope})
        return JSONResponse(content=tokens, headers={"Cache-Control": "no-store"})

    if grant_type == "refresh_token":
        if "refresh_token" not in client["grant_types"]:
            return _error(400, "unsupported_grant_type", "This client may not use refresh tokens.")
        token = _load_token(form.get("refresh_token", ""))
        if token is None or token["kind"] != "refresh" or token["client_id"] != client["id"]:
            return _error(400, "invalid_grant", "Refresh token is not recognised.")
        if token["revoked_at"]:
            # A rotated/revoked refresh token presented again = possible
            # theft. Kill the whole family (OAuth 2.1 §4.3.1).
            _revoke_family(token["family_id"])
            _audit(token["tenant_id"], client["id"], "refresh_reuse_detected",
                   token["principal_id"], {})
            return _error(400, "invalid_grant", "Refresh token reuse detected; grant revoked.")
        if _parse_iso(token["expires_at"]) <= _now():
            return _error(400, "invalid_grant", "Refresh token expired.")
        requested = _parse_scopes(form.get("scope"))
        if requested is None or not set(requested) <= set(token["scope"].split()):
            return _error(400, "invalid_scope", "Requested scope exceeds the original grant.")
        scope = " ".join(requested) if requested else token["scope"]
        with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
            claimed = conn.execute(
                "UPDATE oauth_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                (_iso(_now()), token["id"]),
            ).rowcount
        if claimed != 1:
            _revoke_family(token["family_id"])
            return _error(400, "invalid_grant", "Refresh token reuse detected; grant revoked.")
        tokens = _issue_tokens(
            client_id=client["id"], tenant_id=token["tenant_id"],
            principal_id=token["principal_id"], role=token["role"], scope=scope,
            resource=token["resource"], family_id=token["family_id"],
        )
        _audit(token["tenant_id"], client["id"], "token_refreshed",
               token["principal_id"], {"scope": scope})
        return JSONResponse(content=tokens, headers={"Cache-Control": "no-store"})

    return _error(400, "unsupported_grant_type",
                  "grant_type must be authorization_code or refresh_token.")


@router.post("/oauth/revoke", summary="Token revocation (RFC 7009)")
async def revoke_endpoint(request: Request) -> JSONResponse:
    form = await _form(request)
    try:
        return await asyncio.wait_for(
            run_in_threadpool(_revoke_endpoint_sync, request, form),
            timeout=_OAUTH_DEADLINE_SECONDS)
    except TimeoutError:
        logger.error("oauth_revoke_endpoint_deadline_exceeded")
        return _error(503, "temporarily_unavailable",
                      "OAE took too long to answer. Retry shortly.")


def _revoke_endpoint_sync(request: Request, form: dict[str, str]) -> JSONResponse:
    limited = _rate_limit(request, "oauth-token", 60)
    if limited:
        return limited
    client = _authenticate_client(request, form)
    if isinstance(client, JSONResponse):
        return client
    token = _load_token(form.get("token", ""))
    if token is not None and token["client_id"] == client["id"]:
        if token["kind"] == "refresh":
            _revoke_family(token["family_id"])
        else:
            with db(statement_timeout_ms=_DB_TIMEOUT_MS) as conn:
                conn.execute("UPDATE oauth_tokens SET revoked_at=? WHERE id=? AND revoked_at IS NULL",
                             (_iso(_now()), token["id"]))
        _audit(token["tenant_id"], client["id"], "token_revoked",
               token["principal_id"], {"kind": token["kind"]})
    # RFC 7009: 200 even for unknown tokens, so revocation is not an oracle.
    return JSONResponse(content={}, headers={"Cache-Control": "no-store"})


@router.post("/oauth/introspect", summary="Token introspection (RFC 7662)")
async def introspect_endpoint(request: Request) -> JSONResponse:
    form = await _form(request)
    try:
        return await asyncio.wait_for(
            run_in_threadpool(_introspect_endpoint_sync, request, form),
            timeout=_OAUTH_DEADLINE_SECONDS)
    except TimeoutError:
        logger.error("oauth_introspect_endpoint_deadline_exceeded")
        return _error(503, "temporarily_unavailable",
                      "OAE took too long to answer. Retry shortly.")


def _introspect_endpoint_sync(request: Request, form: dict[str, str]) -> JSONResponse:
    limited = _rate_limit(request, "oauth-token", 60)
    if limited:
        return limited
    authorization = request.headers.get("authorization", "")
    authenticated = False
    if authorization.startswith("Bearer "):
        try:
            principal = require_principal(authorization)
            authenticated = principal.scopes is None  # workspace API key only
        except HTTPException:
            authenticated = False
    if not authenticated:
        client = _authenticate_client(request, form)
        if isinstance(client, JSONResponse) or client["token_endpoint_auth_method"] == "none":
            return _error(401, "invalid_client",
                          "Introspection needs client credentials or a workspace API key.")
    token = _load_token(form.get("token", ""))
    if (
        token is None or token["revoked_at"]
        or _parse_iso(token["expires_at"]) <= _now()
    ):
        return JSONResponse(content={"active": False}, headers={"Cache-Control": "no-store"})
    return JSONResponse(
        content={
            "active": True,
            "client_id": token["client_id"],
            "token_type": "Bearer",
            "scope": token["scope"],
            "exp": int(_parse_iso(token["expires_at"]).timestamp()),
            "sub": token["principal_id"],
            "tenant_id": token["tenant_id"],
            "role": token["role"],
        },
        headers={"Cache-Control": "no-store"},
    )


@router.get("/.well-known/oauth-authorization-server",
            summary="Authorization-server metadata (RFC 8414)")
def authorization_server_metadata(request: Request) -> JSONResponse:
    issuer = issuer_url(request)
    return JSONResponse(content={
        "issuer": issuer,
        "authorization_endpoint": f"{issuer}/oauth/authorize",
        "token_endpoint": f"{issuer}/oauth/token",
        "registration_endpoint": f"{issuer}/oauth/register",
        "revocation_endpoint": f"{issuer}/oauth/revoke",
        "introspection_endpoint": f"{issuer}/oauth/introspect",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "code_challenge_methods_supported": ["S256"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "scopes_supported": list(SCOPES),
        "service_documentation": f"{issuer}/documentation",
    })
