"""OAuth callback must never strand the browser on a raw 502 page."""
import time

import httpx
from fastapi.testclient import TestClient

from oae.api import tool_connections as tc
from oae.api.app import app


def _client(tmp_path):
    import oae.api.db as database
    database.settings.database_url = f"sqlite:///{tmp_path}/cb.db"
    tc._ENSURED.clear()
    return TestClient(app, follow_redirects=False)


def _state(client):
    created = client.post("/v1/tenants", json={"name": "Callback Tenant"})
    assert created.status_code == 201
    body = created.json()
    return tc._sign_state({
        "tenant_id": body["tenant_id"], "principal_id": "test-principal",
        "kind": "github", "name": "GitHub", "nonce": "n",
        "exp": int(time.time()) + 600})


def test_bad_state_redirects_home_not_400_json(tmp_path):
    client = _client(tmp_path)
    r = client.get("/v1/tool-connections/oauth/github/callback",
                   params={"code": "x", "state": "bad.bad"})
    assert r.status_code == 303
    assert r.headers["location"].startswith("/?connect_error=github")


def test_token_error_redirects_home_with_reason(tmp_path, monkeypatch):
    client = _client(tmp_path)
    state = _state(client)
    monkeypatch.setattr(tc, "oauth_config", lambda kind: {
        "client_id": "id", "client_secret": "secret",
        "token_url": "https://github.com/login/oauth/access_token",
        "scopes": []})

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, *a, **k):
            return httpx.Response(200, json={
                "error": "bad_verification_code",
                "error_description": "The code passed is incorrect or expired."})
    monkeypatch.setattr(tc.httpx, "Client", FakeClient)
    r = client.get("/v1/tool-connections/oauth/github/callback",
                   params={"code": "used", "state": state})
    assert r.status_code == 303
    assert "connect_error=github" in r.headers["location"]
    assert "incorrect" in r.headers["location"]


def test_transport_error_redirects_home(tmp_path, monkeypatch):
    client = _client(tmp_path)
    state = _state(client)
    monkeypatch.setattr(tc, "oauth_config", lambda kind: {
        "client_id": "id", "client_secret": "secret",
        "token_url": "https://github.com/login/oauth/access_token",
        "scopes": []})

    class BoomClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def post(self, *a, **k):
            raise httpx.ConnectTimeout("slow")
    monkeypatch.setattr(tc.httpx, "Client", BoomClient)
    r = client.get("/v1/tool-connections/oauth/github/callback",
                   params={"code": "x", "state": state})
    assert r.status_code == 303
    assert "connect_error=github" in r.headers["location"]
