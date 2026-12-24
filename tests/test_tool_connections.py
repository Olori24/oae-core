"""Connected tools: MCP client, built-ins, encryption, approval gate, audit."""

import httpx
import pytest
from fastapi.testclient import TestClient

from oae.api import tool_connections as tc
from oae.api.app import app


def _client(tmp_path):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path / 'tools.db'}"
    tc._ENSURED.clear()
    return TestClient(app)


def _tenant(client, name="Tools Tenant"):
    created = client.post("/v1/tenants", json={"name": name})
    assert created.status_code == 201
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


class FakeMcpTransport:
    """In-process external MCP server speaking Streamable HTTP JSON-RPC."""

    def __init__(self):
        self.calls = []

    def __call__(self, method, url, *, headers=None, json_body=None):
        payload = json_body or {}
        rpc_method = payload.get("method")
        if rpc_method == "initialize":
            result = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake"}}
        elif rpc_method == "notifications/initialized":
            return httpx.Response(202)
        elif rpc_method == "tools/list":
            result = {"tools": [
                {"name": "lookup", "description": "read", "annotations": {"readOnlyHint": True}},
                {"name": "send_message", "description": "write", "annotations": {"readOnlyHint": False}},
            ]}
        elif rpc_method == "tools/call":
            self.calls.append(payload["params"])
            result = {"content": [{"type": "text", "text": "done"}], "tool": payload["params"]["name"]}
        else:
            result = {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": result})


@pytest.fixture()
def fake_mcp(monkeypatch):
    fake = FakeMcpTransport()
    monkeypatch.setattr(tc, "_http_request", fake)
    monkeypatch.setattr(tc, "validate_public_url", lambda url: url)
    return fake


def test_mcp_connection_discover_read_and_write_approval(tmp_path, fake_mcp):
    client = _client(tmp_path)
    headers = _tenant(client)
    created = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "mcp_http", "name": "Fake MCP", "base_url": "https://mcp.example.com/mcp",
        "credential": "secret-token-value",
    })
    assert created.status_code == 201, created.text
    connection = created.json()
    assert connection["has_credential"] is True
    assert "secret-token-value" not in created.text
    assert "credential_encrypted" not in connection

    tested = client.post(f"/v1/tool-connections/{connection['id']}/test", headers=headers)
    assert tested.status_code == 200, tested.text
    tools = {tool["name"]: tool for tool in tested.json()["tools"]}
    assert tools["lookup"]["read_only"] is True
    assert tools["send_message"]["read_only"] is False

    read = client.post(f"/v1/tool-connections/{connection['id']}/tools/lookup/call",
                       headers=headers, json={"arguments": {"q": "x"}})
    assert read.status_code == 200 and read.json()["status"] == "executed"

    write = client.post(f"/v1/tool-connections/{connection['id']}/tools/send_message/call",
                        headers=headers, json={"arguments": {"text": "hi"}})
    assert write.status_code == 202, write.text
    approval_id = write.json()["approval_id"]
    assert [c["name"] for c in fake_mcp.calls] == ["lookup"]  # write not executed yet

    approved = client.post(f"/v1/tool-call-approvals/{approval_id}/approve",
                           headers=headers, json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "executed"
    assert approved.json()["self_approved"] is True  # owner, recorded
    assert [c["name"] for c in fake_mcp.calls] == ["lookup", "send_message"]

    events = client.get("/v1/tool-connection-events", headers=headers).json()["events"]
    types = {event["event_type"] for event in events}
    assert {"connection_created", "connection_tested", "tool_call_executed",
            "tool_call_approval_requested", "tool_call_approved"} <= types
    assert "secret-token-value" not in str(events)


def test_credential_encryption_roundtrip_and_tamper():
    stored = tc.encrypt_credential("tenant-1", "my-token")
    assert "my-token" not in stored
    assert tc.decrypt_credential("tenant-1", stored) == "my-token"
    with pytest.raises(Exception):
        tc.decrypt_credential("tenant-2", stored)


def test_builtin_web_and_http_write_gate(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    monkeypatch.setattr(tc, "validate_public_url", lambda url: url)
    monkeypatch.setattr(tc, "_http_request", lambda method, url, **kw: httpx.Response(
        200, json={"method": method, "url": url}))
    created = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "http_api", "name": "API", "base_url": "https://api.example.com"})
    connection_id = created.json()["id"]
    get = client.post(f"/v1/tool-connections/{connection_id}/tools/request/call",
                      headers=headers, json={"arguments": {"method": "GET", "path": "/items"}})
    assert get.status_code == 200 and get.json()["result"]["body"]["method"] == "GET"
    post = client.post(f"/v1/tool-connections/{connection_id}/tools/request/call",
                       headers=headers, json={"arguments": {"method": "POST", "path": "/items", "json": {}}})
    assert post.status_code == 202
    rejected = client.post(f"/v1/tool-call-approvals/{post.json()['approval_id']}/reject",
                           headers=headers, json={})
    assert rejected.json()["status"] == "rejected"


def test_ssrf_and_validation(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    monkeypatch.setattr(tc.settings, "app_env", "production")
    bad = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "mcp_http", "name": "Bad", "base_url": "https://127.0.0.1/mcp"})
    assert bad.status_code == 422
    bad_kind = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "shell", "name": "Nope"})
    assert bad_kind.status_code == 422
    catalog = client.get("/v1/tool-connections/catalog", headers=headers)
    assert {item["kind"] for item in catalog.json()["catalog"]} == {
        "mcp_http", "github", "vercel", "http_api", "web"}
    client.cookies.clear()
    unauthenticated = client.get("/v1/tool-connections")
    assert unauthenticated.status_code == 401


def test_vercel_read_and_deploy_approval_gate(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    calls = []
    def fake(method, url, **kw):
        calls.append((method, url, kw.get("headers", {}).get("Authorization")))
        return httpx.Response(200, json={"projects": [], "deployments": [], "id": "dpl_1"})
    monkeypatch.setattr(tc, "_http_request", fake)
    missing = client.post("/v1/tool-connections", headers=headers, json={"kind": "vercel", "name": "Vercel"})
    assert missing.status_code == 422
    created = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "vercel", "name": "Vercel", "credential": "vercel-token-value"})
    assert created.status_code == 201, created.text
    assert "vercel-token-value" not in created.text
    cid = created.json()["id"]
    read = client.post(f"/v1/tool-connections/{cid}/tools/list_projects/call", headers=headers, json={"arguments": {}})
    assert read.status_code == 200 and read.json()["status"] == "executed"
    assert calls[-1][1].startswith("https://api.vercel.com/v9/projects")
    deploy = client.post(f"/v1/tool-connections/{cid}/tools/create_deployment/call",
                         headers=headers, json={"arguments": {"name": "demo", "target": "preview"}})
    assert deploy.status_code == 202
    assert all(c[0] == "GET" for c in calls)  # deploy not executed before approval
    events = client.get("/v1/tool-connection-events", headers=headers).json()["events"]
    assert "vercel-token-value" not in str(events)


def test_invalid_tokens_rejected_and_github_public_ok(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    def fake(method, url, **kw):
        auth = kw.get("headers", {}).get("Authorization", "")
        if "bad" in auth:
            return httpx.Response(401, json={"message": "bad credentials"})
        return httpx.Response(200, json={"login": "octocat", "rate": {}})
    monkeypatch.setattr(tc, "_http_request", fake)
    bad_vercel = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "vercel", "name": "Vercel", "credential": "bad-token"})
    assert bad_vercel.status_code == 422
    assert "vercel.com/account/tokens" in bad_vercel.text
    bad_github = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "github", "name": "GitHub", "credential": "bad-token"})
    assert bad_github.status_code == 422
    public_github = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "github", "name": "GitHub public"})
    assert public_github.status_code == 201, public_github.text
    # persistence: connections survive a fresh client/session with same key
    fresh = TestClient(app)
    listed = fresh.get("/v1/tool-connections", headers=headers)
    assert listed.status_code == 200
    assert [c["kind"] for c in listed.json()["connections"]] == ["github"]


def test_github_whoami_list_and_disconnect_guard(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    monkeypatch.setattr(tc, "_http_request", lambda method, url, **kw: httpx.Response(
        200, json=[{"full_name": "octocat/Hello-World"}] if "/repos" in url else {"login": "octocat"}))
    cid = client.post("/v1/tool-connections", headers=headers,
                      json={"kind": "github", "name": "GitHub public"}).json()["id"]
    who = client.post(f"/v1/tool-connections/{cid}/tools/whoami/call", headers=headers, json={"arguments": {}})
    assert who.status_code == 200 and "Public GitHub" in who.json()["result"]["detail"]
    listed = client.post(f"/v1/tool-connections/{cid}/tools/list_repositories/call",
                         headers=headers, json={"arguments": {"owner": "octocat"}})
    assert listed.status_code == 200 and listed.json()["result"][0]["full_name"] == "octocat/Hello-World"
    alias = client.post(f"/v1/tool-connections/{cid}/tools/get_repository/call",
                        headers=headers, json={"arguments": {"owner": "octocat", "repo": "Hello-World"}})
    assert alias.status_code == 200
    client.post(f"/v1/tool-connections/{cid}/disconnect", headers=headers)
    assert client.post(f"/v1/tool-connections/{cid}/test", headers=headers).status_code == 409
    assert client.post(f"/v1/tool-connections/{cid}/tools/whoami/call",
                       headers=headers, json={"arguments": {}}).status_code == 409
    back = client.post(f"/v1/tool-connections/{cid}/reconnect", headers=headers, json={})
    assert back.status_code == 200 and back.json()["status"] == "connected"


def test_web_tool_aliases(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    monkeypatch.setattr(tc, "validate_public_url", lambda url: url)
    monkeypatch.setattr(tc, "_http_request", lambda method, url, **kw: httpx.Response(
        200, text='<a class="result__a" href="https://example.com">Example</a>'))
    cid = client.post("/v1/tool-connections", headers=headers,
                      json={"kind": "web", "name": "Web"}).json()["id"]
    for alias, args in (("fetch", {"url": "https://example.com"}), ("search", {"query": "x"})):
        r = client.post(f"/v1/tool-connections/{cid}/tools/{alias}/call", headers=headers, json={"arguments": args})
        assert r.status_code == 200, r.text


def test_credential_decrypts_across_secret_slots(monkeypatch):
    """API encrypts with pepper; worker only has SECRET_KEY slot (parity gap)."""
    monkeypatch.setattr(tc.settings, "api_key_pepper", "pepper-value")
    monkeypatch.delenv("SECRET_KEY", raising=False)
    stored = tc.encrypt_credential("tenant-1", "sk-test-value")
    # Worker: pepper missing, same value present as SECRET_KEY.
    monkeypatch.setattr(tc.settings, "api_key_pepper", "")
    monkeypatch.setenv("SECRET_KEY", "pepper-value")
    assert tc.decrypt_credential("tenant-1", stored) == "sk-test-value"
    # Truly different secret: plain reconnect guidance, no raw integrity jargon.
    monkeypatch.setenv("SECRET_KEY", "other-value")
    try:
        tc.decrypt_credential("tenant-1", stored)
        raise AssertionError("expected HTTPException")
    except Exception as exc:
        assert "Reconnect" in str(getattr(exc, "detail", exc))
