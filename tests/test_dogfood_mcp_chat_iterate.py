"""Dogfood regressions 2026-12-21: MCP lifecycle, chat replies, iterate.

1. MCP disconnect wiped the credential and reconnect claimed connected
   without verifying; test/try code errors surfaced as masked HTML.
2. POST messages had no assistant reply; greeting -> engineering_task,
   question -> build, identical canned replies collapsed to one
   message_id, heuristic ignored conversation context.
3. Iterate leaked the raw correction prompt onto the hosted page,
   .title() destroyed name casing, preview_url went null mid-rebuild.
"""
import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from oae.api import llm_brain as brain
from oae.api import prompt_missions as pm
from oae.api import tool_connections as tc
from oae.api.app import app


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path}/dogfood.db"
    tc._ENSURED.clear()
    brain._ENSURED.clear()
    for name in ("OAE_LLM_PROVIDER", "OAE_LLM_API_KEY",
                 "AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", None)
    monkeypatch.setattr(tc, "validate_public_url", lambda url: url)
    return TestClient(app)


def _tenant(client, name="Dogfood Tenant"):
    created = client.post("/v1/tenants", json={"name": name})
    assert created.status_code == 201, created.text
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


class _FakeMcp:
    def __init__(self):
        self.mode = "ok"
        self.methods = []

    def __call__(self, method, url, headers=None, json_body=None):
        rpc = (json_body or {}).get("method", "")
        self.methods.append(rpc)
        if self.mode == "http500":
            return httpx.Response(500, text="<html>gateway error</html>")
        if self.mode == "badjson":
            return httpx.Response(200, text="{not json<html>")
        if rpc == "tools/list":
            result = {"tools": [{"name": "lookup", "description": "read",
                                 "annotations": {"readOnlyHint": True}}]}
        elif rpc == "tools/call":
            result = {"content": [{"type": "text", "text": "done"}]}
        else:
            result = {}
        return httpx.Response(200, json={
            "jsonrpc": "2.0", "id": (json_body or {}).get("id"),
            "result": result})


def test_mcp_disconnect_preserves_credential_reconnect_verifies(
        tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    fake = _FakeMcp()
    monkeypatch.setattr(tc, "_http_request", fake)

    created = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "mcp_http", "name": "Fake MCP",
        "base_url": "https://mcp.example.com/mcp",
        "credential": "mcp-secret-token"})
    assert created.status_code == 201, created.text
    cid = created.json()["id"]
    assert created.json()["status"] == "untested"

    tested = client.post(f"/v1/tool-connections/{cid}/test", headers=headers)
    assert tested.status_code == 200 and tested.json()["status"] == "connected"

    disconnected = client.post(
        f"/v1/tool-connections/{cid}/disconnect", headers=headers)
    assert disconnected.json()["status"] == "disconnected"
    # Credential preserved for one-tap reconnect (Remove wipes it).
    assert disconnected.json()["has_credential"] is True
    assert client.post(f"/v1/tool-connections/{cid}/test",
                       headers=headers).status_code == 409

    fake.methods.clear()
    reconnected = client.post(
        f"/v1/tool-connections/{cid}/reconnect", headers=headers, json={})
    assert reconnected.status_code == 200, reconnected.text
    assert reconnected.json()["status"] == "connected"
    assert reconnected.json()["has_credential"] is True
    assert [t["name"] for t in reconnected.json()["tools"]] == ["lookup"]
    # Reconnect actually verified against the MCP server.
    assert "initialize" in fake.methods and "tools/list" in fake.methods
    assert "mcp-secret-token" not in reconnected.text

    # Server now failing: reconnect is an honest JSON error and the
    # connection stays disconnected -- never false "connected".
    client.post(f"/v1/tool-connections/{cid}/disconnect", headers=headers)
    fake.mode = "http500"
    failed = client.post(
        f"/v1/tool-connections/{cid}/reconnect", headers=headers, json={})
    assert failed.status_code == 502
    assert "application/json" in failed.headers["content-type"]
    assert "MCP server returned HTTP 500" in failed.json()["detail"]
    listed = client.get("/v1/tool-connections", headers=headers).json()
    conn = listed["connections"][0]
    assert conn["status"] == "disconnected"
    assert conn["has_credential"] is True
    assert "HTTP 500" in conn["last_error"]


def test_mcp_test_and_try_errors_are_json_detail(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    fake = _FakeMcp()
    monkeypatch.setattr(tc, "_http_request", fake)
    cid = client.post("/v1/tool-connections", headers=headers, json={
        "kind": "mcp_http", "name": "Fake MCP",
        "base_url": "https://mcp.example.com/mcp",
        "credential": "tok"}).json()["id"]
    assert client.post(f"/v1/tool-connections/{cid}/test",
                       headers=headers).status_code == 200

    fake.mode = "badjson"
    tested = client.post(f"/v1/tool-connections/{cid}/test", headers=headers)
    assert tested.status_code == 502
    assert "application/json" in tested.headers["content-type"]
    assert "unreadable" in tested.json()["detail"]
    assert "<html" not in tested.text

    tried = client.post(
        f"/v1/tool-connections/{cid}/tools/lookup/call",
        headers=headers, json={"arguments": {}})
    assert tried.status_code == 502
    assert "application/json" in tried.headers["content-type"]
    assert tried.json()["detail"]

    # Code-caused failure inside a tool call: JSON detail, not HTML 502.
    def boom(connection, credential, tool_name, arguments):
        raise RuntimeError("unexpected shape")

    monkeypatch.setattr(tc, "execute_tool", boom)
    tried = client.post(
        f"/v1/tool-connections/{cid}/tools/lookup/call",
        headers=headers, json={"arguments": {}})
    assert tried.status_code == 502
    assert "Tool call failed (RuntimeError)" in tried.json()["detail"]

    # Corrupt stored credential: JSON-detail HTTPException, not a crash.
    with pytest.raises(HTTPException) as excinfo:
        tc.decrypt_credential("tenant-1", "v1.!!!not-base64!!!")
    assert "could not be read" in excinfo.value.detail


def test_chat_post_messages_replies_intent_and_distinct_ids(
        tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    cid = client.post("/v1/conversations", headers=headers, json={}).json()["id"]

    def send(content):
        r = client.post(f"/v1/conversations/{cid}/messages",
                        headers=headers, json={"content": content})
        assert r.status_code == 200, r.text
        return r.json()

    greeting = send("Hello there my friend")
    assert greeting["messages"][-2]["metadata"]["objective"]["intent"] == "greeting"
    assert greeting["messages"][-1]["role"] == "assistant"
    assert greeting["assistant_reply"]["intent"] == "greeting"
    first_id = greeting["assistant_reply"]["message_id"]

    # Same greeting again: distinct persisted reply, not collapsed.
    greeting2 = send("Hello there my friend")
    assert greeting2["assistant_reply"]["message_id"] != first_id

    # A question mentioning build is a question, answered honestly.
    question = send("How do I build an app?")
    assert question["assistant_reply"]["intent"] == "question"
    assert "can't answer general questions" in question["assistant_reply"]["content"]
    assert "How do I build an app?" in question["assistant_reply"]["content"]

    question2 = send("What is photosynthesis?")
    assert question2["assistant_reply"]["intent"] == "question"
    assert question2["assistant_reply"]["message_id"] != \
        question["assistant_reply"]["message_id"]
    assert question2["assistant_reply"]["content"] != \
        question["assistant_reply"]["content"]
    assert "photosynthesis" in question2["assistant_reply"]["content"]

    reloaded = client.get(f"/v1/conversations/{cid}", headers=headers).json()
    replies = [m for m in reloaded["messages"] if m["message_type"] == "ai_reply"]
    assert len(replies) == 4
    assert len({m["id"] for m in replies}) == 4


@pytest.mark.parametrize("text,intent", [
    ("Is it better to build an app or a website?", "question"),
    ("Tell me how to build an app", "question"),
    ("Can I build an app myself?", "question"),
    ("Can you build me an app for my shop?", "build"),
    ("Hello there my friend, how are you today?", "greeting"),
    ("How do I fix the colour?", "question"),
    ("Fix the colour please", "build"),
])
def test_chat_intent_question_vs_build(text, intent):
    assert brain.chat_intent(text) == intent


def test_chat_context_follow_up_uses_history(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    cid = client.post("/v1/conversations", headers=headers, json={}).json()["id"]

    def send(content):
        r = client.post(f"/v1/conversations/{cid}/messages",
                        headers=headers, json={"content": content})
        assert r.status_code == 200, r.text
        return r.json()["assistant_reply"]

    build = send("Build an app for my bakery with online ordering")
    assert build["intent"] == "build"

    follow = send("What about delivery prices?")
    assert follow["intent"] == "question"
    assert "bakery" in follow["content"].lower()
    assert "can't answer general questions" in follow["content"]

    yes = send("yes")
    assert "bakery" in yes["content"].lower()
    assert "approve the plan in Preview" in yes["content"]

    greeting = send("hello")
    assert "Hello again" in greeting["content"]
    assert "bakery" in greeting["content"].lower()


def test_iterate_strips_raw_prompt_and_preserves_casing():
    mission = {"id": "12345678-x", "prompt": "Build an app for my bakery",
               "name": "Bakery Orders",
               "brief": {"domain": "bakery",
                         "update_notes": ["legacy raw prompt SECRETXYZ"]},
               "evidence": {}}
    summary = pm.apply_correction(
        mission,
        "Rename it to NSOS McBakery and add iPhone Case for ₦5,000 "
        "please keep this secret note XYZ")
    assert mission["name"] == "NSOS McBakery"
    assert "NSOS McBakery" in summary and "iPhone Case" in summary
    assert "secret note" not in summary
    assert all("secret" not in n.lower()
               for n in mission["brief"]["update_notes"][1:])
    page = pm.render_preview_html(mission, {"file_count": 1, "generation": {}})
    assert "NSOS McBakery" in page and "iPhone Case" in page
    assert "secret note XYZ" not in page
    assert "SECRETXYZ" not in page  # legacy raw notes never render
    assert "Updates you asked for" not in page


def test_iterate_preview_url_kept_during_rebuild():
    mission = {
        "id": "12345678-x", "status": "building", "name": "Bakery",
        "evidence": {
            "preview": {"slug": "bakery-12345678",
                        "preview_path": "/preview/12345678-x/tok"},
            "versions": [{"version": 1, "prompt": "Build a bakery app",
                          "html": "<html>secret snapshot</html>"}],
        },
    }
    public = pm._public(mission)
    assert public["preview_url"]
    assert public["live_url"] == "/apps/bakery-12345678"
    assert public["live_path"] == "/apps/bakery-12345678"
    assert "secret snapshot" not in str(public)
