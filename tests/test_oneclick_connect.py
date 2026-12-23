"""One-click connect: no API-key/secret paste for Claude/ChatGPT/Muse or Vercel."""
from __future__ import annotations

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from oae.api.app import app
from oae.api.config import settings
from oae.api.tool_connections import OAUTH_PROVIDERS

REDIRECT = "https://claude.ai/api/mcp/auth_callback"


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/oneclick.db")
    monkeypatch.setattr(settings, "durable_jobs_enabled", False)
    monkeypatch.setattr(settings, "worker_authorization_enforcement_enabled", False)
    monkeypatch.setattr(settings, "public_base_url", "https://oae.example.test")


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(client):
    r = client.post("/oauth/register", json={
        "client_name": "Claude", "redirect_uris": [REDIRECT],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "token_endpoint_auth_method": "none"})
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def params(client_id, challenge):
    return {"client_id": client_id, "redirect_uri": REDIRECT,
            "response_type": "code", "scope": "oae:read oae:write",
            "state": "s1", "code_challenge": challenge,
            "code_challenge_method": "S256",
            "resource": "https://oae.example.test/mcp"}


def test_consent_page_needs_no_paste_and_autoprovisions():
    client = TestClient(app)
    _, challenge = pkce()
    page = client.get("/oauth/authorize", params=params(register(client), challenge))
    assert page.status_code == 200
    assert "no API key or secret to paste" in page.text
    assert 'id="api_key" name="api_key" type="password" required' not in page.text
    assert "/v1/tenants" in page.text  # one-click workspace creation
    assert "connect-src 'self'" in page.headers["content-security-policy"]


def test_tenant_creation_signs_device_in_then_consent_is_one_click():
    client = TestClient(app)
    created = client.post("/v1/tenants", json={"name": "One Click WS"})
    assert created.status_code == 201, created.text
    assert "oae_session" in created.headers.get("set-cookie", "")
    verifier, challenge = pkce()
    p = params(register(client), challenge)
    page = client.get("/oauth/authorize", params=p)
    assert "Signed in to your OAE workspace" in page.text
    # Approve with NO api_key field at all -- session cookie only.
    approved = client.post("/oauth/authorize",
                           data={**p, "decision": "approve"},
                           follow_redirects=False)
    assert approved.status_code == 302, approved.text
    code = parse_qs(urlparse(approved.headers["location"]).query)["code"][0]
    token = client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code,
        "redirect_uri": REDIRECT, "client_id": p["client_id"],
        "code_verifier": verifier})
    assert token.status_code == 200, token.text
    assert token.json()["access_token"].startswith("oae_at_")


def test_session_revoke_blocks_consent():
    client = TestClient(app)
    assert client.post("/v1/tenants", json={"name": "Revoke WS"}).status_code == 201
    assert client.delete("/v1/session").status_code == 200
    _, challenge = pkce()
    p = params(register(client), challenge)
    denied = client.post("/oauth/authorize",
                         data={**p, "decision": "approve"},
                         follow_redirects=False)
    assert denied.status_code == 200
    assert "could not sign this device in" in denied.text


def test_vercel_uses_documented_install_flow():
    assert OAUTH_PROVIDERS["vercel"]["authorize_url"] == \
        "https://vercel.com/integrations/oae/new"
