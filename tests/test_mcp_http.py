"""Tests for the MCP Streamable HTTP transport (POST /mcp).

The HTTP transport must expose exactly the governed stdio tool surface,
require a tenant API key bearer on every request, and enforce the same
tenant/role/authorization rules as the REST API it dispatches to.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from oae.api.app import app
from oae.api.auth import create_api_key
from oae.api.config import Settings, settings
from oae.api.db import db
from oae.mcp.tools import TOOL_NAMES

ACCEPT = {"Accept": "application/json, text/event-stream"}


@pytest.fixture(autouse=True)
def isolated_runtime(tmp_path, monkeypatch):
    """Pin a fresh SQLite database with durable jobs/enforcement off.

    Other suite tests (notably the PostgreSQL build-mission integration
    test, which only runs in CI) assign ``settings.database_url`` /
    ``durable_jobs_enabled`` / ``worker_authorization_enforcement_enabled``
    directly without restoring them. These tests assert the non-durable
    governance behaviour, so they must not inherit that leaked state.
    """
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/mcp-http.db")
    monkeypatch.setattr(settings, "durable_jobs_enabled", False)
    monkeypatch.setattr(settings, "worker_authorization_enforcement_enabled", False)


def make_tenant(client: TestClient) -> tuple[str, dict[str, str]]:
    # Provision directly instead of POST /v1/tenants: tenant creation is
    # strict-rate-limited per client IP across the whole suite, and these
    # tests need several tenants in a burst. Tenant creation over HTTP is
    # covered elsewhere; MCP auth against the issued key is what matters.
    tenant_id = str(uuid4())
    with db() as conn:
        conn.execute(
            "INSERT INTO tenants(id,name,created_at) VALUES(?,?,?)",
            (tenant_id, f"MCP HTTP {uuid4().hex[:8]}",
             datetime.now(timezone.utc).isoformat()),
        )
    key = create_api_key(tenant_id)
    return key, {"Authorization": f"Bearer {key}", **ACCEPT}


def principal_key(client: TestClient, owner_headers: dict[str, str], role: str) -> dict[str, str]:
    issued = client.post(
        "/v1/principal-keys",
        json={"principal_role": role, "principal_id": f"{role}-{uuid4().hex[:8]}"},
        headers=owner_headers,
    )
    assert issued.status_code == 201
    return {"Authorization": f"Bearer {issued.json()['api_key']}", **ACCEPT}


def rpc(client: TestClient, headers: dict[str, str], method: str,
        params: dict | None = None, request_id: int = 1):
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}},
        headers=headers,
    )


def call_tool(client: TestClient, headers: dict[str, str], name: str, arguments: dict):
    response = rpc(client, headers, "tools/call", {"name": name, "arguments": arguments})
    assert response.status_code == 200
    return response.json()["result"]


# -- discovery / OAuth-ready metadata ---------------------------------------


def test_protected_resource_metadata_is_honest_about_oauth():
    client = TestClient(app)
    for path in ("/.well-known/oauth-protected-resource",
                 "/.well-known/oauth-protected-resource/mcp"):
        response = client.get(path)
        assert response.status_code == 200
        body = response.json()
        assert body["resource"].endswith("/mcp")
        # This origin is its own authorization server (oae.api.oauth).
        assert body["authorization_servers"] == [body["resource"].removesuffix("/mcp")]
        assert body["bearer_methods_supported"] == ["header"]
        assert body["scopes_supported"] == ["oae:read", "oae:write", "oae:approve"]


def test_protected_resource_uses_configured_public_base_url(monkeypatch):
    monkeypatch.setattr(settings, "public_base_url", "https://oae.example.test")
    client = TestClient(app)
    body = client.get("/.well-known/oauth-protected-resource").json()
    assert body["resource"] == "https://oae.example.test/mcp"
    challenge = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                            headers=ACCEPT)
    assert challenge.status_code == 401
    assert 'resource_metadata="https://oae.example.test/.well-known/' \
        'oauth-protected-resource"' in challenge.headers["www-authenticate"]


@pytest.mark.parametrize("value", [
    "http://oae.example.test",            # plaintext non-local
    "https://oae.example.test/subpath",   # path is not an origin
    "https://user:pass@oae.example.test",  # embedded credentials
    "not-a-url",
])
def test_public_base_url_validation_rejects_unsafe_origins(value):
    with pytest.raises(ValueError):
        Settings(_env_file=None, public_base_url=value)


def test_public_base_url_validation_normalizes():
    assert Settings(_env_file=None, public_base_url="https://oae.example.test/").public_base_url \
        == "https://oae.example.test"
    assert Settings(_env_file=None, public_base_url="http://127.0.0.1:8000").public_base_url \
        == "http://127.0.0.1:8000"


# -- authentication ----------------------------------------------------------


def test_mcp_requires_bearer_key_and_challenges_with_discovery():
    client = TestClient(app)
    response = rpc(client, dict(ACCEPT), "initialize", {"protocolVersion": "2025-06-18"})
    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["www-authenticate"]
    assert "/.well-known/oauth-protected-resource" in response.headers["www-authenticate"]
    assert response.headers["cache-control"] == "no-store"


def test_mcp_rejects_invalid_key_without_leaking_it():
    client = TestClient(app)
    bad_key = "oae_not-a-real-key-1234567890"
    response = rpc(client, {"Authorization": f"Bearer {bad_key}", **ACCEPT}, "tools/list")
    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["www-authenticate"]
    assert bad_key not in response.text


# -- protocol lifecycle ------------------------------------------------------


def test_initialize_notification_tools_list_and_ping():
    client = TestClient(app)
    _, headers = make_tenant(client)
    initialized = rpc(client, headers, "initialize", {"protocolVersion": "2025-06-18"})
    assert initialized.status_code == 200
    result = initialized.json()["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["serverInfo"]["name"] == "oae-core"
    # Stateless transport: no session id is issued or required.
    assert "mcp-session-id" not in initialized.headers

    notification = client.post(
        "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=headers)
    assert notification.status_code == 202
    assert notification.content == b""

    tools = rpc(client, headers, "tools/list").json()["result"]["tools"]
    assert [tool["name"] for tool in tools] == list(TOOL_NAMES)
    assert rpc(client, headers, "ping").json()["result"] == {}
    unknown = rpc(client, headers, "resources/list").json()
    assert unknown["error"]["code"] == -32601


def test_protocol_guards():
    client = TestClient(app)
    _, headers = make_tenant(client)

    for method in ("GET", "DELETE"):
        response = client.request(method, "/mcp", headers=headers)
        assert response.status_code == 405
        assert response.headers["allow"] == "POST"

    wrong_type = client.post("/mcp", content="{}", headers={**headers, "Content-Type": "text/plain"})
    assert wrong_type.status_code == 415

    bad_accept = rpc(client, {**headers, "Accept": "text/html"}, "ping")
    assert bad_accept.status_code == 406

    bad_version = rpc(client, {**headers, "MCP-Protocol-Version": "1999-01-01"}, "ping")
    assert bad_version.status_code == 400

    batch = client.post(
        "/mcp",
        json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}],
        headers=headers,
    )
    assert batch.status_code == 400
    assert batch.json()["error"]["code"] == -32600

    parse_error = client.post(
        "/mcp", content="{not json", headers={**headers, "Content-Type": "application/json"})
    assert parse_error.status_code == 400
    assert parse_error.json()["error"]["code"] == -32700

    oversized = client.post(
        "/mcp",
        content=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping",
                            "params": {"pad": "x" * (300 * 1024)}}),
        headers={**headers, "Content-Type": "application/json"},
    )
    assert oversized.status_code == 413


def test_origin_allowlist_when_configured(monkeypatch):
    client = TestClient(app)
    _, headers = make_tenant(client)
    monkeypatch.setattr(settings, "mcp_allowed_origins", ["https://claude.ai"])
    denied = rpc(client, {**headers, "Origin": "https://evil.example"}, "ping")
    assert denied.status_code == 403
    allowed = rpc(client, {**headers, "Origin": "https://claude.ai"}, "ping")
    assert allowed.status_code == 200
    # Server-side clients send no Origin and remain allowed.
    assert rpc(client, headers, "ping").status_code == 200


def test_mcp_rate_limit_per_tenant(monkeypatch):
    client = TestClient(app)
    _, headers = make_tenant(client)
    monkeypatch.setattr(settings, "api_control_rate_limit_per_minute", 1)
    assert rpc(client, headers, "ping").status_code == 200
    # Fixed-window limiter: if a minute boundary falls between calls the
    # second request starts a fresh window, so allow one extra attempt.
    limited = rpc(client, headers, "ping")
    if limited.status_code == 200:
        limited = rpc(client, headers, "ping")
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "60"


# -- governed tool dispatch ---------------------------------------------------


def test_whoami_and_tenant_isolation():
    client = TestClient(app)
    _, headers_a = make_tenant(client)
    _, headers_b = make_tenant(client)

    whoami = call_tool(client, headers_a, "oae_whoami", {})
    assert whoami["isError"] is False
    tenant_a = whoami["structuredContent"]["tenant_id"]

    created = call_tool(client, headers_a, "oae_create_mission",
                        {"operation": "verify", "payload": {"success": True, "checks": ["smoke"]}})
    assert created["isError"] is False
    mission_id = created["structuredContent"]["id"]

    # The other tenant cannot see or read tenant A's mission.
    listed_b = call_tool(client, headers_b, "oae_list_missions", {})
    assert mission_id not in [job["id"] for job in listed_b["structuredContent"]["items"]]
    stolen = call_tool(client, headers_b, "oae_mission_status", {"mission_id": mission_id})
    assert stolen["isError"] is True
    assert "404" in stolen["content"][0]["text"]
    assert tenant_a != call_tool(client, headers_b, "oae_whoami", {})["structuredContent"]["tenant_id"]


def test_viewer_is_read_only_operator_can_write():
    client = TestClient(app)
    _, owner = make_tenant(client)
    viewer = principal_key(client, owner, "viewer")
    operator = principal_key(client, owner, "operator")

    assert call_tool(client, viewer, "oae_list_repositories", {})["isError"] is False
    denied = call_tool(client, viewer, "oae_register_repository", {"external_id": "psf/requests"})
    assert denied["isError"] is True
    assert "403" in denied["content"][0]["text"]
    denied_mission = call_tool(client, viewer, "oae_create_mission", {"operation": "verify"})
    assert denied_mission["isError"] is True

    registered = call_tool(client, operator, "oae_register_repository",
                           {"external_id": "psf/requests"})
    assert registered["isError"] is False
    repository_id = registered["structuredContent"]["id"]
    pinned = call_tool(client, operator, "oae_pin_repository_revision",
                       {"repository_id": repository_id, "commit_sha": "a" * 40})
    assert pinned["isError"] is False
    assert pinned["structuredContent"]["commit_sha"] == "a" * 40
    workspaces = call_tool(client, viewer, "oae_list_workspaces", {})
    assert workspaces["isError"] is False


def test_build_governance_over_http():
    client = TestClient(app)
    _, owner = make_tenant(client)
    operator = principal_key(client, owner, "operator")

    # No authorization_id: refused by the tool layer before any dispatch.
    refused = call_tool(client, operator, "oae_create_mission", {"operation": "build"})
    assert refused["isError"] is True
    assert "authorization_id" in refused["content"][0]["text"]

    # A fabricated authorization_id does not grant build authority.
    fabricated = call_tool(client, operator, "oae_create_mission",
                           {"operation": "build", "authorization_id": "not-approved"})
    assert fabricated["isError"] is True

    # Worker authorization itself is unavailable without PostgreSQL durable
    # jobs (this test runtime): a clear tool error, never a silent approval.
    requested = call_tool(client, operator, "oae_request_authorization", {"scope": {}})
    assert requested["isError"] is True
    for name, arguments in (
        ("oae_authorization_status", {"authorization_id": "missing"}),
        ("oae_approve_authorization", {"authorization_id": "missing"}),
        ("oae_revoke_authorization", {"authorization_id": "missing"}),
    ):
        approver = principal_key(client, owner, "approver")
        assert call_tool(client, approver, name, arguments)["isError"] is True

    # Health is authenticated over HTTP but otherwise mirrors stdio.
    health = call_tool(client, operator, "oae_health", {})
    assert health["isError"] is False
    assert health["structuredContent"]["status"] == "ok"

    # Raw credentials are rejected by schema validation, never stored.
    raw_credential = call_tool(
        client, operator, "oae_register_repository",
        {"external_id": "psf/requests", "credential_ref": "not-a-reference"},
    )
    assert raw_credential["isError"] is True
    assert "422" in raw_credential["content"][0]["text"]


def test_mission_evidence_over_http_never_invents():
    client = TestClient(app)
    _, owner = make_tenant(client)
    created = call_tool(client, owner, "oae_create_mission",
                        {"operation": "verify", "payload": {"success": True, "checks": ["x"]}})
    mission_id = created["structuredContent"]["id"]
    evidence = call_tool(client, owner, "oae_mission_evidence", {"mission_id": mission_id})
    assert evidence["isError"] is False
    assert evidence["structuredContent"]["mission_id"] == mission_id
    # Whatever state the mission is in, evidence is reported as persisted.
    if evidence["structuredContent"]["status"] not in {"completed", "failed", "succeeded"}:
        assert evidence["structuredContent"]["evidence"] is None
