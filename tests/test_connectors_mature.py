"""Mature connectors: catalog, OAuth one-click, lifecycle metadata."""

import httpx
from fastapi.testclient import TestClient

from oae.api import tool_connections as tc
from oae.api.app import app


def _client(tmp_path):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path}/oae.db"
    tc._ENSURED.clear()
    return TestClient(app, follow_redirects=False)


def _tenant(client):
    created = client.post("/v1/tenants", json={"name": "Connectors Tenant"})
    assert created.status_code == 201
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


def test_catalog_mature_auth_methods(tmp_path, monkeypatch):
    monkeypatch.delenv("GITHUB_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("GITHUB_OAUTH_CLIENT_SECRET", raising=False)
    client = _client(tmp_path)
    headers = _tenant(client)
    catalog = client.get("/v1/tool-connections/catalog", headers=headers).json()["catalog"]
    by_kind = {c["kind"]: c for c in catalog}
    github = by_kind["github"]
    assert github["category"] == "Code"
    oauth = [m for m in github["auth_methods"] if m["type"] == "oauth"][0]
    assert oauth["available"] is False  # honest until operator registers app
    assert oauth["scopes"]
    assert any(t["name"] == "list_repositories" for t in github["tools"])
    assert by_kind["vercel"]["category"] == "Deployment"


def test_oauth_start_unconfigured_is_honest_503(tmp_path, monkeypatch):
    monkeypatch.delenv("VERCEL_OAUTH_CLIENT_ID", raising=False)
    monkeypatch.delenv("VERCEL_OAUTH_CLIENT_SECRET", raising=False)
    client = _client(tmp_path)
    headers = _tenant(client)
    response = client.post("/v1/tool-connections/oauth/vercel/start", headers=headers, json={})
    assert response.status_code == 503
    assert "token" in response.json()["detail"]


def test_oauth_flow_creates_connection_without_leaking_token(tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "cid")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "csecret")
    client = _client(tmp_path)
    headers = _tenant(client)
    start = client.post("/v1/tool-connections/oauth/github/start", headers=headers,
                        json={"name": "My GitHub"})
    assert start.status_code == 200, start.text
    url = start.json()["authorize_url"]
    assert url.startswith("https://github.com/login/oauth/authorize?")
    assert "scope=read%3Auser+repo" in url
    state = url.split("state=")[1].split("&")[0]

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def post(self, url, data=None, headers=None):
            assert data["code"] == "code123"
            return httpx.Response(200, json={"access_token": "gho_secret_token"})

    monkeypatch.setattr(tc.httpx, "Client", FakeClient)
    monkeypatch.setattr(tc, "validate_builtin",
                        lambda kind, cred: {"account_label": "octocat", "scopes": ["repo"]})
    callback = client.get(f"/v1/tool-connections/oauth/github/callback?code=code123&state={state}")
    assert callback.status_code == 303
    assert "gho_secret_token" not in callback.text
    connections = client.get("/v1/tool-connections", headers=headers).json()["connections"]
    assert len(connections) == 1
    conn = connections[0]
    assert conn["auth_method"] == "oauth"
    assert conn["account_label"] == "octocat"
    assert conn["scopes"] == ["repo"]
    assert conn["status"] == "connected" and conn["has_credential"] is True
    assert "gho_secret_token" not in str(conn)

    # Tampered state refused.
    bad = client.get("/v1/tool-connections/oauth/github/callback?code=x&state=bad.bad",
                     follow_redirects=False)
    assert bad.status_code == 303  # resilient: home with reason, no raw error page
    assert "connect_error=github" in bad.headers["location"]

    # Disconnect keeps the encrypted credential for one-tap verified
    # reconnect (Remove/DELETE is the wipe path), keeps record.
    disconnected = client.post(f"/v1/tool-connections/{conn['id']}/disconnect", headers=headers)
    assert disconnected.status_code == 200
    assert disconnected.json()["status"] == "disconnected"
    assert disconnected.json()["has_credential"] is True


def test_token_connect_records_account_and_health(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "validate_builtin",
                        lambda kind, cred: {"account_label": "bolaji", "scopes": []})
    client = _client(tmp_path)
    headers = _tenant(client)
    created = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "vercel", "name": "My Vercel", "credential": "tok123"})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["account_label"] == "bolaji"
    assert body["auth_method"] == "token"
    assert body["health"] == "connected"
    assert body["last_tested_at"]
    assert "tok123" not in created.text
