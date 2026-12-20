"""Slice B audit regressions: mobile drawer/status, connector honesty.

Covers: drawer CSS cascade, OAuth callback HTML injection, approve after
disconnect + double-approve, ?connected= feedback, Try-it false success
(MCP isError / empty web / public whoami), test-failure stale UI,
duplicate Connect-now rows, chat scroll container, build failure in a
closed sheet, and the voice-mic Permissions-Policy.
"""
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from oae.api import tool_connections as tc
from oae.api.app import app

ROOT = Path(__file__).resolve().parents[1]
COMMAND_CSS = (ROOT / "frontend/command.css").read_text()
COMMAND_JS = (ROOT / "frontend/command.js").read_text()
PROMPT_JS = (ROOT / "frontend/prompt-mission.js").read_text()


def _client(tmp_path):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path}/oae.db"
    tc._ENSURED.clear()
    return TestClient(app, follow_redirects=False)


def _tenant(client):
    created = client.post("/v1/tenants", json={"name": "Slice B Tenant"})
    assert created.status_code == 201
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


def _mcp(monkeypatch, *, is_error=False):
    calls = []

    def fake(method, url, *, headers=None, json_body=None):
        payload = json_body or {}
        rpc = payload.get("method")
        if rpc == "initialize":
            result = {"protocolVersion": "2025-06-18", "serverInfo": {"name": "fake"}}
        elif rpc == "notifications/initialized":
            return httpx.Response(202)
        elif rpc == "tools/list":
            result = {"tools": [
                {"name": "lookup", "annotations": {"readOnlyHint": True}},
                {"name": "send_message", "annotations": {"readOnlyHint": False}},
            ]}
        elif rpc == "tools/call":
            calls.append(payload["params"]["name"])
            result = ({"isError": True, "content": [{"type": "text", "text": "boom"}]}
                      if is_error else
                      {"content": [{"type": "text", "text": "done"}]})
        else:
            result = {}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": payload.get("id"), "result": result})

    monkeypatch.setattr(tc, "_http_request", fake)
    monkeypatch.setattr(tc, "validate_public_url", lambda url: url)
    return calls


def _mcp_connection(client, headers):
    created = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "mcp_http", "name": "Fake MCP", "base_url": "https://mcp.example.com/mcp"})
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    assert client.post(f"/v1/tool-connections/{cid}/test", headers=headers).status_code == 200
    return cid


# -- CSS cascade / mobile status -------------------------------------------

def test_drawer_close_backdrop_not_killed_by_later_cascade():
    # Mobile rules must win at <=760px: no unscoped display:none after them.
    mobile = COMMAND_CSS.index(".oae-drawer-close{display:grid}")
    tail = COMMAND_CSS[mobile:]
    assert ".oae-drawer-close{display:none" not in tail.replace(
        "@media(min-width:761px){.oae-drawer-close{display:none}", "")
    assert "@media(min-width:761px){.oae-drawer-close{display:none}.oae-drawer-backdrop{display:none}}" in COMMAND_CSS
    assert ".oae-drawer-backdrop{display:block;position:fixed" in COMMAND_CSS


def test_mobile_status_visible():
    assert ".oae-status-text{display:none}" not in COMMAND_CSS
    assert ".oae-status-text{display:inline" in COMMAND_CSS
    assert ".oae-composer-foot span:last-child{display:none}" not in COMMAND_CSS


def test_chat_scroll_targets_stage_container():
    assert 'document.querySelector(".oae-chat-stage")' in COMMAND_JS
    assert '$("oae-messages").scrollTop' not in COMMAND_JS
    assert "scrollChatToEnd()" in COMMAND_JS


def test_microphone_permissions_policy_allows_self():
    client = TestClient(app)
    policy = client.get("/").headers["permissions-policy"]
    assert "microphone=(self)" in policy
    assert "microphone=()" not in policy
    assert "not-allowed" in COMMAND_JS  # denial is surfaced, not silent


# -- OAuth callback injection + connected feedback --------------------------

def test_oauth_callback_error_is_escaped(tmp_path):
    client = _client(tmp_path)
    payload = "<script>alert(1)</script>"
    r = client.get("/v1/tool-connections/oauth/github/callback",
                   params={"error": payload, "error_description": payload},
                   follow_redirects=False)
    # Resilient callback: never a raw error page; redirect home with the
    # reason URL-encoded (injection payload never reflected as HTML).
    assert r.status_code == 303
    assert r.headers["location"].startswith("/?connect_error=github")
    assert payload not in r.text


def test_connected_param_gives_frontend_feedback():
    assert 'params.get("connected")' in COMMAND_JS
    assert "handleOAuthReturn()" in COMMAND_JS
    assert "connected ✓" in COMMAND_JS
    assert "history.replaceState" in COMMAND_JS


# -- approve after disconnect / double-approve ------------------------------

def test_approve_after_disconnect_never_executes(tmp_path, monkeypatch):
    calls = _mcp(monkeypatch)
    client = _client(tmp_path)
    headers = _tenant(client)
    cid = _mcp_connection(client, headers)
    write = client.post(f"/v1/tool-connections/{cid}/tools/send_message/call",
                        headers=headers, json={"arguments": {"text": "hi"}})
    assert write.status_code == 202
    approval_id = write.json()["approval_id"]
    assert client.post(f"/v1/tool-connections/{cid}/disconnect", headers=headers).status_code == 200
    approved = client.post(f"/v1/tool-call-approvals/{approval_id}/approve",
                           headers=headers, json={})
    assert approved.status_code == 409, approved.text
    assert calls == []  # write never ran
    approvals = client.get("/v1/tool-call-approvals", headers=headers).json()["approvals"]
    assert approvals[0]["status"] == "cancelled"
    # Reconnecting must not resurrect the cancelled approval.
    client.post(f"/v1/tool-connections/{cid}/reconnect", headers=headers, json={})
    again = client.post(f"/v1/tool-call-approvals/{approval_id}/approve",
                        headers=headers, json={})
    assert again.status_code == 409
    assert calls == []


def test_double_approve_executes_once(tmp_path, monkeypatch):
    calls = _mcp(monkeypatch)
    client = _client(tmp_path)
    headers = _tenant(client)
    cid = _mcp_connection(client, headers)
    write = client.post(f"/v1/tool-connections/{cid}/tools/send_message/call",
                        headers=headers, json={"arguments": {}})
    approval_id = write.json()["approval_id"]
    first = client.post(f"/v1/tool-call-approvals/{approval_id}/approve",
                        headers=headers, json={})
    second = client.post(f"/v1/tool-call-approvals/{approval_id}/approve",
                         headers=headers, json={})
    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert calls == ["send_message"]


# -- Try-it false success ----------------------------------------------------

def test_mcp_is_error_is_a_failure_not_success(tmp_path, monkeypatch):
    _mcp(monkeypatch, is_error=True)
    client = _client(tmp_path)
    headers = _tenant(client)
    cid = _mcp_connection(client, headers)
    read = client.post(f"/v1/tool-connections/{cid}/tools/lookup/call",
                       headers=headers, json={"arguments": {}})
    assert read.status_code == 502, read.text
    assert "boom" in read.json()["detail"]


def test_web_search_http_error_is_failure(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    created = client.post("/v1/tool-connections", headers=headers,
                          json={"kind": "web", "name": "Web fetch & search"})
    cid = created.json()["id"]
    monkeypatch.setattr(tc, "_http_request",
                        lambda method, url, **kw: httpx.Response(503, text="down"))
    read = client.post(f"/v1/tool-connections/{cid}/tools/search_web/call",
                       headers=headers, json={"arguments": {"query": "x"}})
    assert read.status_code == 502


def test_try_it_frontend_interprets_empty_and_public_results():
    for marker in ("tryItMessage", "r.isError", "no results",
                   "public connection, no account", "awaiting_approval"):
        assert marker in COMMAND_JS, marker


# -- duplicate Connect-now rows ----------------------------------------------

def test_repeat_connect_now_does_not_duplicate(tmp_path, monkeypatch):
    monkeypatch.setattr(tc, "validate_builtin",
                        lambda kind, cred: {"account_label": None, "scopes": []})
    client = _client(tmp_path)
    headers = _tenant(client)
    ids = set()
    for _ in range(3):
        created = client.post("/v1/tool-connections", headers=headers,
                              json={"kind": "github", "name": "GitHub"})
        assert created.status_code == 201, created.text
        ids.add(created.json()["id"])
    assert len(ids) == 1
    connections = client.get("/v1/tool-connections", headers=headers).json()["connections"]
    assert len(connections) == 1
    # Catalog card reflects the existing connection instead of re-offering.
    assert "existingByKind" in COMMAND_JS
    assert '"Connected ✓"' in COMMAND_JS


# -- test failure stale UI ----------------------------------------------------

def test_failed_test_records_error_and_frontend_refreshes(tmp_path, monkeypatch):
    client = _client(tmp_path)
    headers = _tenant(client)
    created = client.post("/v1/tool-connections", headers=headers,
                          json={"kind": "web", "name": "Web fetch & search"})
    cid = created.json()["id"]

    def boom(connection, credential):
        from fastapi import HTTPException
        raise HTTPException(502, "search backend down")

    monkeypatch.setattr(tc, "discover_tools", boom)
    tested = client.post(f"/v1/tool-connections/{cid}/test", headers=headers)
    assert tested.status_code == 502
    row = client.get("/v1/tool-connections", headers=headers).json()["connections"][0]
    assert row["status"] == "error"
    assert "search backend down" in (row["last_error"] or "")
    # Frontend refreshes both lists on failure and shows last_error.
    assert "last error: " in COMMAND_JS
    assert COMMAND_JS.count("loadConnectedTools(); loadToolCatalog();") >= 3


# -- build failure in closed sheet --------------------------------------------

def test_build_failure_surfaces_outside_closed_sheet():
    for marker in ("FAILED_STATUSES", "notifyIfFailed", "Preview ⚠",
                   "...FAILED_STATUSES].includes(mission.status)"):
        assert marker in PROMPT_JS, marker
    # Premium loaders: honest failed words + retry, sheet still opens.
    assert 'message(`Failed to create mission: ${e.message}`);' in PROMPT_JS
    assert '"Retry creating mission"' in PROMPT_JS
