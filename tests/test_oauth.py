"""OAuth 2.1 authorization server tests (Claude/ChatGPT MCP connectors).

Full flow: dynamic registration -> authorize consent (workspace API key)
-> code + PKCE -> token -> MCP tools/list + read call, plus scope denial,
PKCE failure, code reuse, refresh rotation/reuse, revocation and expiry.
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from oae.api.app import app
from oae.api.auth import create_principal_api_key, hash_key
from oae.api.config import settings
from oae.api.db import db

REDIRECT = "https://claude.ai/api/mcp/auth_callback"
ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/oauth.db")
    monkeypatch.setattr(settings, "durable_jobs_enabled", False)
    monkeypatch.setattr(settings, "worker_authorization_enforcement_enabled", False)
    monkeypatch.setattr(settings, "public_base_url", "https://oae.example.test")


def make_key(role: str = "owner") -> tuple[str, str]:
    tenant_id = str(uuid4())
    with db() as conn:
        conn.execute(
            "INSERT INTO tenants(id,name,created_at) VALUES(?,?,?)",
            (tenant_id, f"OAuth {uuid4().hex[:8]}", datetime.now(timezone.utc).isoformat()),
        )
    issued = create_principal_api_key(
        tenant_id, principal_id=f"{role}-{uuid4().hex[:8]}", principal_role=role
    )
    return tenant_id, issued.api_key


def pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()
    ).rstrip(b"=").decode()
    return verifier, challenge


def register(client: TestClient, **overrides) -> dict:
    body = {
        "client_name": "Claude",
        "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }
    body.update(overrides)
    response = client.post("/oauth/register", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def authorize_params(client_id: str, challenge: str, scope: str = "oae:read oae:write") -> dict:
    return {
        "client_id": client_id,
        "redirect_uri": REDIRECT,
        "response_type": "code",
        "scope": scope,
        "state": "state-123",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": "https://oae.example.test/mcp",
    }


def consent(client: TestClient, params: dict, api_key: str, decision: str = "approve"):
    return client.post(
        "/oauth/authorize",
        data={**params, "api_key": api_key, "decision": decision},
        follow_redirects=False,
    )


def full_flow(client: TestClient, role: str = "owner",
              scope: str = "oae:read oae:write") -> tuple[dict, dict, str]:
    _, api_key = make_key(role)
    registered = register(client)
    verifier, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge, scope)
    page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    assert "Connect Claude to OAE?" in page.text
    approved = consent(client, params, api_key)
    assert approved.status_code == 302, approved.text
    query = parse_qs(urlparse(approved.headers["location"]).query)
    assert query["state"] == ["state-123"]
    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code",
        "code": query["code"][0],
        "redirect_uri": REDIRECT,
        "client_id": registered["client_id"],
        "code_verifier": verifier,
    })
    assert token.status_code == 200, token.text
    return registered, token.json(), api_key


def rpc(client: TestClient, token: str, method: str, params: dict | None = None):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers={"Authorization": f"Bearer {token}", **ACCEPT},
    )


# -- discovery ---------------------------------------------------------------

def test_authorization_server_metadata():
    client = TestClient(app)
    body = client.get("/.well-known/oauth-authorization-server").json()
    assert body["issuer"] == "https://oae.example.test"
    assert body["authorization_endpoint"] == "https://oae.example.test/oauth/authorize"
    assert body["token_endpoint"] == "https://oae.example.test/oauth/token"
    assert body["registration_endpoint"] == "https://oae.example.test/oauth/register"
    assert body["code_challenge_methods_supported"] == ["S256"]
    assert body["scopes_supported"] == ["oae:read", "oae:write", "oae:approve"]
    resource = client.get("/.well-known/oauth-protected-resource").json()
    assert resource["authorization_servers"] == ["https://oae.example.test"]


# -- registration --------------------------------------------------------------

def test_registration_rejects_bad_redirects_and_scopes():
    client = TestClient(app)
    for body in (
        {"redirect_uris": ["http://evil.example/callback"]},
        {"redirect_uris": ["https://claude.ai/callback#fragment"]},
        {"redirect_uris": []},
        {"redirect_uris": [REDIRECT], "scope": "oae:admin"},
        {"redirect_uris": [REDIRECT], "grant_types": ["client_credentials"]},
    ):
        response = client.post("/oauth/register", json=body)
        assert response.status_code == 400, body
    loopback = client.post("/oauth/register", json={
        "redirect_uris": ["http://127.0.0.1:8765/callback"]})
    assert loopback.status_code == 201


def test_confidential_client_secret_issued_once_and_hashed():
    client = TestClient(app)
    registered = register(client, token_endpoint_auth_method="client_secret_post")
    assert registered["client_secret"].startswith("oae_cs_")
    with db() as conn:
        row = conn.execute(
            "SELECT secret_hash FROM oauth_clients WHERE id=?", (registered["client_id"],)
        ).fetchone()
    assert row[0] == hash_key(registered["client_secret"])
    assert registered["client_secret"] not in row[0]


# -- full flow -----------------------------------------------------------------

def test_full_flow_token_works_on_mcp():
    client = TestClient(app)
    _, tokens, _ = full_flow(client)
    assert tokens["token_type"] == "Bearer"
    assert tokens["expires_in"] == 3600
    assert tokens["scope"] == "oae:read oae:write"
    assert tokens["access_token"].startswith("oae_at_")
    assert tokens["refresh_token"].startswith("oae_rt_")

    listed = rpc(client, tokens["access_token"], "tools/list")
    assert listed.status_code == 200
    assert len(listed.json()["result"]["tools"]) == 20
    health = rpc(client, tokens["access_token"], "tools/call",
                 {"name": "oae_health", "arguments": {}})
    assert health.status_code == 200
    assert health.json()["result"]["isError"] is False
    # Tokens are hashed at rest.
    with db() as conn:
        hashes = [row[0] for row in conn.execute("SELECT token_hash FROM oauth_tokens")]
    assert tokens["access_token"] not in hashes
    assert hash_key(tokens["access_token"]) in hashes


def test_api_key_still_works_on_mcp():
    client = TestClient(app)
    _, api_key = make_key("viewer")
    assert rpc(client, api_key, "tools/list").status_code == 200


def test_scope_denial_on_mcp_and_rest():
    client = TestClient(app)
    _, tokens, _ = full_flow(client, scope="oae:read")
    denied = rpc(client, tokens["access_token"], "tools/call",
                 {"name": "oae_create_mission", "arguments": {}})
    assert denied.status_code == 403
    assert 'error="insufficient_scope"' in denied.headers["www-authenticate"]
    assert 'scope="oae:write"' in denied.headers["www-authenticate"]
    approve_denied = rpc(client, tokens["access_token"], "tools/call",
                         {"name": "oae_approve_authorization",
                          "arguments": {"authorization_id": "x"}})
    assert approve_denied.status_code == 403
    # Read scope still reads.
    assert rpc(client, tokens["access_token"], "tools/call",
               {"name": "oae_list_missions", "arguments": {}}).status_code == 200


def test_role_caps_granted_scope():
    client = TestClient(app)
    _, viewer_key = make_key("viewer")
    registered = register(client)
    _, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge, "oae:read oae:write")
    response = consent(client, params, viewer_key)
    assert response.status_code == 200  # consent re-rendered with error
    assert "cannot grant" in response.text


def test_consent_deny_and_bad_key():
    client = TestClient(app)
    _, api_key = make_key()
    registered = register(client)
    _, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    denied = consent(client, params, api_key, decision="deny")
    assert denied.status_code == 302
    assert parse_qs(urlparse(denied.headers["location"]).query)["error"] == ["access_denied"]
    bad = consent(client, params, "oae_not-a-real-key")
    assert bad.status_code == 200
    assert "could not sign this device in" in bad.text


def test_authorize_rejects_unregistered_redirect_and_missing_pkce():
    client = TestClient(app)
    registered = register(client)
    _, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    params["redirect_uri"] = "https://evil.example/callback"
    response = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert response.status_code == 200  # error page, never redirects there
    assert "not registered" in response.text

    params = authorize_params(registered["client_id"], challenge)
    del params["code_challenge"]
    del params["code_challenge_method"]
    response = client.get("/oauth/authorize", params=params, follow_redirects=False)
    assert response.status_code == 302
    assert parse_qs(urlparse(response.headers["location"]).query)["error"] == ["invalid_request"]


# -- token endpoint --------------------------------------------------------------

def test_pkce_failure_and_code_reuse():
    client = TestClient(app)
    _, api_key = make_key()
    registered = register(client)
    verifier, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    approved = consent(client, params, api_key)
    code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]

    wrong_verifier, _ = pkce()
    failed = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": registered["client_id"], "code_verifier": wrong_verifier,
    })
    assert failed.status_code == 400
    assert failed.json()["error"] == "invalid_grant"

    ok = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": registered["client_id"], "code_verifier": verifier,
    })
    assert ok.status_code == 200
    reuse = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": registered["client_id"], "code_verifier": verifier,
    })
    assert reuse.status_code == 400
    assert reuse.json()["error"] == "invalid_grant"


def test_refresh_rotation_and_reuse_revokes_family():
    client = TestClient(app)
    registered, tokens, _ = full_flow(client)
    refreshed = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
        "client_id": registered["client_id"],
    })
    assert refreshed.status_code == 200, refreshed.text
    new_tokens = refreshed.json()
    assert new_tokens["refresh_token"] != tokens["refresh_token"]
    assert rpc(client, new_tokens["access_token"], "tools/list").status_code == 200

    reuse = client.post("/oauth/token", data={
        "grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
        "client_id": registered["client_id"],
    })
    assert reuse.status_code == 400
    # Family revoked: the rotated access token is dead too.
    assert rpc(client, new_tokens["access_token"], "tools/list").status_code == 401


def test_revocation_and_introspection():
    client = TestClient(app)
    registered, tokens, api_key = full_flow(client)
    introspected = client.post(
        "/oauth/introspect", data={"token": tokens["access_token"]},
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert introspected.status_code == 200
    assert introspected.json()["active"] is True
    assert introspected.json()["scope"] == "oae:read oae:write"

    revoked = client.post("/oauth/revoke", data={
        "token": tokens["access_token"], "client_id": registered["client_id"]})
    assert revoked.status_code == 200
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401
    after = client.post(
        "/oauth/introspect", data={"token": tokens["access_token"]},
        headers={"Authorization": f"Bearer {api_key}"},
    )
    assert after.json() == {"active": False}
    # Unknown token revocation is still 200 (not an oracle).
    assert client.post("/oauth/revoke", data={
        "token": "oae_at_unknown", "client_id": registered["client_id"]}).status_code == 200


def test_expired_access_token_rejected():
    client = TestClient(app)
    _, tokens, _ = full_flow(client)
    past = (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat()
    with db() as conn:
        conn.execute("UPDATE oauth_tokens SET expires_at=? WHERE token_hash=?",
                     (past, hash_key(tokens["access_token"])))
    assert rpc(client, tokens["access_token"], "tools/list").status_code == 401


def test_confidential_client_must_authenticate_at_token_endpoint():
    client = TestClient(app)
    _, api_key = make_key()
    registered = register(client, token_endpoint_auth_method="client_secret_post")
    verifier, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    code = parse_qs(urlparse(consent(client, params, api_key).headers["location"]).query)["code"][0]
    no_secret = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": registered["client_id"], "code_verifier": verifier,
    })
    assert no_secret.status_code == 401
    assert no_secret.json()["error"] == "invalid_client"
    with_secret = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": registered["client_id"], "code_verifier": verifier,
        "client_secret": registered["client_secret"],
    })
    assert with_secret.status_code == 200


def test_oauth_handlers_offload_blocking_db_work_to_threadpool():
    """Regression: async OAuth handlers ran sync DB work on the event loop,
    so parallel Connect clicks serialised for 60-120s and timed out (500).
    Every async OAuth endpoint must delegate to its sync implementation
    via run_in_threadpool (same pattern as /mcp)."""
    import inspect

    from oae.api import oauth

    for handler, sync_impl in (
        (oauth.register_client, "_register_client_sync"),
        (oauth.authorize_decision, "_authorize_decision_sync"),
        (oauth.token_endpoint, "_token_endpoint_sync"),
        (oauth.revoke_endpoint, "_revoke_endpoint_sync"),
        (oauth.introspect_endpoint, "_introspect_endpoint_sync"),
    ):
        source = inspect.getsource(handler)
        assert "run_in_threadpool" in source, handler.__name__
        assert sync_impl in source, handler.__name__

def test_consent_page_has_single_submit_guard():
    _, api_key = make_key()
    with TestClient(app) as client:
        registered = register(client)
        _, challenge = pkce()
        params = authorize_params(registered["client_id"], challenge)
        page = client.get("/oauth/authorize", params=params)
    assert page.status_code == 200
    assert 'id="consent-form"' in page.text
    assert "Connecting…" in page.text
    assert "script-src 'unsafe-inline'" in page.headers["content-security-policy"]


def test_consent_uses_single_db_checkout(monkeypatch):
    """Regression: consent made ~5 sequential pool checkouts (rate-limit,
    client, auth, code, audit); through the transaction pooler each cost
    ~0.5s and retry storms queued threadpool threads on the pool --
    the silent Connect hang. One checkout/transaction now."""
    from oae.api import oauth

    client = TestClient(app)
    _, api_key = make_key()
    registered = register(client)
    _, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    oauth.ensure_oauth_tables()
    calls = []
    real_db = oauth.db

    def counting_db(*args, **kwargs):
        calls.append(kwargs)
        return real_db(*args, **kwargs)

    monkeypatch.setattr(oauth, "db", counting_db)
    response = consent(client, params, api_key)
    assert response.status_code == 302, response.text
    assert len(calls) == 1, calls
    assert calls[0].get("statement_timeout_ms")


def test_consent_deadline_never_silent_hang(monkeypatch):
    """A stuck DB thread must still produce a visible answer."""
    import time as time_module

    from oae.api import oauth

    client = TestClient(app)
    _, api_key = make_key()
    registered = register(client)
    _, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    monkeypatch.setattr(oauth, "_OAUTH_DEADLINE_SECONDS", 0.2)
    monkeypatch.setattr(
        oauth, "_authorize_decision_sync",
        lambda request, form: time_module.sleep(2))
    started = time_module.monotonic()
    response = consent(client, params, api_key)
    assert time_module.monotonic() - started < 1.5
    assert "timed out" in response.text


def test_consent_csp_allows_registered_redirect_origin():
    """Regression: form-action 'self' made browsers silently block the
    consent POST 302 back to Claude (stuck Connecting..., server ok)."""
    client = TestClient(app)
    _, api_key = make_key()
    registered = register(client)
    _, challenge = pkce()
    params = authorize_params(registered["client_id"], challenge)
    page = client.get("/oauth/authorize", params=params)
    csp = page.headers["content-security-policy"]
    assert "form-action 'self' https://claude.ai" in csp, csp
    response = consent(client, params, api_key)
    assert response.status_code == 302
    assert response.headers["location"].startswith(REDIRECT)
    assert "form-action 'self' https://claude.ai" in \
        response.headers["content-security-policy"]
