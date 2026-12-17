"""Tests for the governed OAE MCP server (stdio JSON-RPC, API-backed tools)."""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest

from oae.mcp.client import OaeApiClient, OaeApiError, validate_base_url
from oae.mcp.server import McpServer, run_stdio
from oae.mcp.tools import TOOL_NAMES, TOOLS, ToolInputError, call_tool

REPO_ROOT = Path(__file__).resolve().parents[1]
API_KEY = "dummy-test-key"  # not a credential; redaction fixture


class FakeTransport:
    """Records requests and replays canned (status, payload) responses."""

    def __init__(self, responses: list[tuple[int, object]]) -> None:
        self.responses = list(responses)
        self.requests: list[dict] = []

    def __call__(self, method, url, headers, body, timeout):
        self.requests.append(
            {"method": method, "url": url, "headers": dict(headers),
             "body": json.loads(body) if body else None}
        )
        status, payload = self.responses.pop(0)
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        return status, {}, raw


def make_client(responses, *, api_key: str | None = API_KEY):
    transport = FakeTransport(responses)
    client = OaeApiClient(base_url="https://oae.example.test", api_key=api_key, transport=transport)
    return client, transport


def rpc(server: McpServer, method: str, params: dict | None = None, request_id: int = 1):
    return server.handle({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}})


# -- protocol lifecycle ----------------------------------------------------

def test_initialize_negotiates_supported_version_and_advertises_tools():
    client, _ = make_client([])
    response = rpc(McpServer(client), "initialize", {"protocolVersion": "2025-06-18"})
    result = response["result"]
    assert result["protocolVersion"] == "2025-06-18"
    assert result["capabilities"]["tools"] == {"listChanged": False}
    assert result["serverInfo"]["name"] == "oae-core"
    assert "authorization" in result["instructions"]


def test_initialize_falls_back_for_unknown_version():
    client, _ = make_client([])
    response = rpc(McpServer(client), "initialize", {"protocolVersion": "1999-01-01"})
    assert response["result"]["protocolVersion"] == "2025-11-25"


def test_notifications_get_no_response_and_ping_answers():
    client, _ = make_client([])
    server = McpServer(client)
    assert server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.initialized is True
    assert rpc(server, "ping")["result"] == {}


def test_unknown_method_and_invalid_request_are_protocol_errors():
    client, _ = make_client([])
    server = McpServer(client)
    assert rpc(server, "resources/list")["error"]["code"] == -32601
    assert server.handle({"nope": True})["error"]["code"] == -32600


def test_tools_list_is_governed_and_annotated():
    client, _ = make_client([])
    tools = rpc(McpServer(client), "tools/list")["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names == list(TOOL_NAMES)
    # No shell/filesystem/tenant/key-minting escape hatches.
    assert not any(word in name for name in names for word in ("shell", "exec", "file", "tenant", "key"))
    for tool in tools:
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"]["additionalProperties"] is False
        assert set(tool["annotations"]) == {
            "readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"}
    by_name = {tool["name"]: tool for tool in tools}
    assert by_name["oae_mission_status"]["annotations"]["readOnlyHint"] is True
    assert by_name["oae_create_mission"]["annotations"]["readOnlyHint"] is False
    assert by_name["oae_revoke_authorization"]["annotations"]["destructiveHint"] is True


def test_stdio_roundtrip_writes_only_protocol_lines():
    client, _ = make_client([(200, {"status": "ok"})])
    stdin = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"}}) + "\n"
        + json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"
        + "not json\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                      "params": {"name": "oae_health", "arguments": {}}}) + "\n"
    )
    stdout = io.StringIO()
    assert run_stdio(McpServer(client), stdin=stdin, stdout=stdout) == 0
    lines = [json.loads(line) for line in stdout.getvalue().splitlines()]
    assert [line.get("id") for line in lines] == [1, None, 2]
    assert lines[1]["error"]["code"] == -32700
    assert lines[2]["result"]["structuredContent"] == {"status": "ok"}


# -- tool dispatch -----------------------------------------------------------

def test_analyze_repository_queues_governed_mission_with_auth():
    client, transport = make_client([(202, {"id": "job-1", "status": "queued", "operation": "analyze"})])
    result = call_tool(client, "oae_analyze_repository",
                       {"repository_url": "https://github.com/psf/requests", "idempotency_key": "k-1"})
    assert result["id"] == "job-1"
    request = transport.requests[0]
    assert request["method"] == "POST"
    assert request["url"] == "https://oae.example.test/v1/jobs"
    assert request["headers"]["Authorization"] == f"Bearer {API_KEY}"
    assert request["body"] == {
        "operation": "analyze",
        "payload": {"repository_url": "https://github.com/psf/requests"},
        "idempotency_key": "k-1",
    }


def test_analyze_rejects_non_github_urls_without_calling_api():
    client, transport = make_client([])
    with pytest.raises(ToolInputError):
        call_tool(client, "oae_analyze_repository", {"repository_url": "https://evil.example/x/y"})
    assert transport.requests == []


def test_build_mission_without_authorization_is_refused_before_api_call():
    client, transport = make_client([])
    with pytest.raises(ToolInputError, match="authorization_id"):
        call_tool(client, "oae_create_mission", {"operation": "build", "payload": {"stage": "bootstrap"}})
    assert transport.requests == []


def test_build_mission_with_authorization_and_payload_guards():
    client, transport = make_client([(202, {"id": "job-2", "status": "queued", "operation": "build"})])
    call_tool(client, "oae_create_mission",
              {"operation": "build", "payload": {"stage": "bootstrap"}, "authorization_id": "auth-1"})
    assert transport.requests[0]["body"]["authorization_id"] == "auth-1"
    with pytest.raises(ToolInputError):
        call_tool(client, "oae_create_mission",
                  {"operation": "review", "payload": {"_authorization_id": "spoof"}})


def test_mission_evidence_extracts_envelope_and_never_invents():
    mission = {
        "id": "job-3", "status": "completed", "operation": "analyze",
        "created_at": "2026-12-16T00:00:00Z", "updated_at": "2026-12-16T00:01:00Z",
        "result": {"schema_version": "1.0", "summary": "done", "repository": "psf/requests",
                   "evidence": {"file_count": 42}},
    }
    client, _ = make_client([(200, mission)])
    evidence = call_tool(client, "oae_mission_evidence", {"mission_id": "job-3"})
    assert evidence["evidence"] == {"file_count": 42}
    assert evidence["summary"] == "done"

    client, _ = make_client([(200, {**mission, "status": "running", "result": None})])
    pending = call_tool(client, "oae_mission_evidence", {"mission_id": "job-3"})
    assert pending["status"] == "running"
    assert pending["evidence"] is None and pending["summary"] is None


def test_mission_status_waits_for_terminal_state():
    client, transport = make_client([
        (200, {"id": "job-4", "status": "running"}),
        (200, {"id": "job-4", "status": "completed"}),
    ])
    result = call_tool(client, "oae_mission_status",
                       {"mission_id": "job-4", "wait_seconds": 10}, sleep=lambda _s: None)
    assert result["status"] == "completed"
    assert len(transport.requests) == 2


def test_authorization_lifecycle_maps_to_governed_routes():
    client, transport = make_client([
        (202, {"id": "auth-9", "status": "pending"}),
        (200, {"id": "auth-9", "status": "approved"}),
        (200, {"id": "auth-9", "status": "revoked"}),
    ])
    call_tool(client, "oae_request_authorization", {"scope": {"repository_id": "repo-1"}})
    call_tool(client, "oae_approve_authorization",
              {"authorization_id": "auth-9", "decision_reason": "reviewed scope"})
    call_tool(client, "oae_revoke_authorization", {"authorization_id": "auth-9"})
    assert [r["url"] for r in transport.requests] == [
        "https://oae.example.test/v1/worker-authorizations",
        "https://oae.example.test/v1/worker-authorizations/auth-9/approve",
        "https://oae.example.test/v1/worker-authorizations/auth-9/revoke",
    ]
    assert transport.requests[0]["body"]["operation"] == "build"
    assert transport.requests[1]["body"] == {"decision_reason_redacted": "reviewed scope"}


def test_register_repository_derives_credential_free_clone_url():
    client, transport = make_client([(201, {"id": "repo-1"})])
    call_tool(client, "oae_register_repository", {"external_id": "psf/requests"})
    assert transport.requests[0]["body"]["clone_url"] == "https://github.com/psf/requests.git"


def test_unknown_arguments_and_tools_are_rejected():
    client, transport = make_client([])
    with pytest.raises(ToolInputError):
        call_tool(client, "oae_health", {"surprise": True})
    with pytest.raises(ToolInputError):
        call_tool(client, "oae_shell", {})
    assert transport.requests == []


# -- client safety -------------------------------------------------------------

def test_missing_api_key_is_a_clear_tool_error_but_health_still_works():
    client, transport = make_client([(200, {"status": "ok"})], api_key=None)
    server = McpServer(client)
    error = rpc(server, "tools/call", {"name": "oae_whoami", "arguments": {}})["result"]
    assert error["isError"] is True
    assert "OAE_API_KEY" in error["content"][0]["text"]
    ok = rpc(server, "tools/call", {"name": "oae_health", "arguments": {}})["result"]
    assert ok["isError"] is False
    assert "Authorization" not in transport.requests[0]["headers"]


def test_api_errors_are_tool_errors_and_never_leak_the_key():
    client, _ = make_client([(403, {"detail": f"bad key {API_KEY}"})])
    result = rpc(McpServer(client), "tools/call",
                 {"name": "oae_whoami", "arguments": {}})["result"]
    assert result["isError"] is True
    assert API_KEY not in result["content"][0]["text"]
    assert "403" in result["content"][0]["text"]


@pytest.mark.parametrize("url", [
    "http://oae.example.test",                 # plaintext non-local
    "https://user:pass@oae.example.test",      # embedded credentials
    "https://oae.example.test/?token=x",       # query string
    "ftp://oae.example.test",
    "not-a-url",
])
def test_base_url_validation_rejects_unsafe_urls(url):
    with pytest.raises(ValueError):
        validate_base_url(url)


@pytest.mark.parametrize("url,expected", [
    ("https://oae.example.test/", "https://oae.example.test"),
    ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
    ("http://localhost:8000/oae", "http://localhost:8000/oae"),
])
def test_base_url_validation_accepts_safe_urls(url, expected):
    assert validate_base_url(url) == expected


def test_oversized_api_response_is_refused():
    client, _ = make_client([(200, b"x" * (2 * 1024 * 1024 + 1))])
    with pytest.raises(OaeApiError, match="size limit"):
        client.whoami()


def test_client_from_env():
    client = OaeApiClient.from_env(
        {"OAE_BASE_URL": "https://oae.example.test", "OAE_API_KEY": "k", "OAE_MCP_TIMEOUT_SECONDS": "999"})
    assert client.base_url == "https://oae.example.test"
    assert client.timeout_seconds == 120.0


# -- manifest & example configs stay in sync ----------------------------------

def test_manifest_and_examples_match_tool_surface():
    manifest = json.loads((REPO_ROOT / "mcp-manifest.json").read_text())
    assert [tool["name"] for tool in manifest["tools"]] == list(TOOL_NAMES)
    assert manifest["transport"] == ["stdio", "streamable-http"]
    assert manifest["remote"]["endpoint_path"] == "/mcp"
    # OAuth authorization server is claimed honestly, with remaining gates.
    assert "OAuth 2.1 authorization server" in manifest["remote"]["oauth_status"]
    assert {var["name"] for var in manifest["environment"]} == {
        "OAE_BASE_URL", "OAE_API_KEY", "OAE_MCP_TIMEOUT_SECONDS"}

    for example in ("claude-desktop.json", "claude-code.mcp.json"):
        config = json.loads((REPO_ROOT / "examples" / "mcp" / example).read_text())
        server = next(iter(config["mcpServers"].values()))
        assert server["args"][-2:] == ["-m", "oae.mcp"]
        assert "OAE_API_KEY" in server["env"]

    chatgpt = json.loads((REPO_ROOT / "examples" / "mcp" / "chatgpt-remote.example.json").read_text())
    assert chatgpt["type"] == "mcp"
    assert chatgpt["server_url"].startswith("https://")
    assert chatgpt["server_url"].endswith("/mcp")
    assert chatgpt["require_approval"] == "always"
    # The example must not pretend OAuth or stdio reachability exists.
    assert "OAuth" in chatgpt["_comment"]
    assert "stdio" in chatgpt["_comment"]

    remote = json.loads((REPO_ROOT / "examples" / "mcp" / "claude-code-remote.mcp.json").read_text())
    server = next(iter(remote["mcpServers"].values()))
    assert server["type"] == "http"
    assert server["url"].endswith("/mcp")
    assert server["headers"]["Authorization"].startswith("Bearer ")


def test_tool_schemas_are_json_serializable():
    json.dumps(TOOLS)
