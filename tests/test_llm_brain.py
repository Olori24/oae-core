"""LLM brain: providers, BYOK encryption, brief inference, guards, chat."""
import json

import pytest
from fastapi.testclient import TestClient

from oae.api import llm_brain as brain
from oae.api.app import app

BRIEF = {
    "product_name": "Solar Booking Studio", "problem": "Solar quotes and bookings",
    "users": ["Customers", "Owner"], "core_workflows": ["Quote calculator", "Booking"],
    "screens": ["Quote", "Booking", "Dashboard"], "entities": ["Customer", "Booking"],
    "auth": "Email", "integrations": [], "payments": True, "notifications": True,
    "deployment": "Web app", "build_ready": True, "missing": [],
}


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path / 'brain.db'}"
    brain._ENSURED.clear()
    for name in ("OAE_LLM_PROVIDER", "OAE_LLM_API_KEY", "AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    # BYOK saves now probe the provider; default to a fake transport that
    # answers "ok" so saves verify without network. Tests that need
    # specific replies replace TRANSPORT_OVERRIDE after saving.
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", _fake_transport([]))
    # No DNS in CI sandboxes; URL validation itself is covered by tool tests.
    monkeypatch.setattr(brain, "validate_public_url", lambda url: url)
    return TestClient(app)


def _tenant(client, name="Brain Tenant"):
    created = client.post("/v1/tenants", json={"name": name})
    assert created.status_code == 201, created.text
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


def _fake_transport(responses):
    calls = []

    def transport(url, headers, payload, timeout):
        calls.append({"url": url, "headers": headers, "payload": payload})
        content = responses.pop(0) if responses else "ok"
        if "anthropic" in url or url.endswith("/v1/messages"):
            return {"content": [{"type": "text", "text": content}],
                    "usage": {"input_tokens": 10, "output_tokens": 5}}
        return {"choices": [{"message": {"content": content}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5}}

    transport.calls = calls
    return transport


def test_heuristic_mode_labelled_without_model(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    status = client.get("/v1/brain/status", headers=headers)
    assert status.json()["brain_mode"] == "heuristic"
    chat = client.post("/v1/ai/respond", headers=headers,
                       json={"messages": [{"role": "user", "content": "Build an app for my solar business"}]})
    assert chat.status_code == 200
    assert chat.json()["brain_mode"] == "heuristic"
    assert chat.json()["model_backed"] is False
    assert "Solar" in chat.json()["response"]


def test_byok_encrypted_and_brief_inference(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    put = client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "model": "fake-model", "api_key": "sk-test-byok-secret",
        "base_url": "https://api.example.com/v1",
    })
    assert put.status_code == 200, put.text
    assert "sk-test-byok-secret" not in put.text
    assert put.json()["has_api_key"] is True
    assert put.json()["verified"] is True
    status = client.get("/v1/brain/status", headers=headers).json()
    assert status == {"brain_mode": "llm", "provider": "openai", "model": "fake-model",
                      "source": "byok", "verified": True, "last_call_status": "completed",
                      "detail": "Model-backed brain configured; the last model call succeeded."}

    transport = _fake_transport([json.dumps(BRIEF)])
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", transport)
    mission = client.post("/v1/prompt-missions", headers=headers,
                          json={"prompt": "Build an app for my solar business"})
    assert mission.status_code == 201, mission.text
    body = mission.json()
    assert body["brief"]["brain_mode"] == "llm"
    assert body["brief"]["product_name"] == "Solar Booking Studio"
    assert body["status"] == "awaiting_approval"  # approval gate preserved
    assert transport.calls[0]["headers"]["Authorization"] == "Bearer sk-test-byok-secret"
    usage = client.get("/v1/brain/usage", headers=headers).json()
    assert usage and usage[0]["operation"] == "brief"
    assert usage[0]["input_tokens"] == 10 and "sk-test" not in json.dumps(usage)


def test_schema_repair_then_fallback(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    client.put("/v1/brain/config", headers=headers, json={
        "provider": "anthropic", "api_key": "sk-ant-test-secret",
        "base_url": "https://api.anthropic.com",
    })
    # First reply invalid, repair reply valid.
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE",
                        _fake_transport(["not json", json.dumps(BRIEF)]))
    mission = client.post("/v1/prompt-missions", headers=headers,
                          json={"prompt": "Build an app for my solar business"})
    assert mission.json()["brief"]["brain_mode"] == "llm"
    # Both replies invalid -> heuristic fallback, honestly labelled.
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE",
                        _fake_transport(["nope", "still nope"]))
    mission2 = client.post("/v1/prompt-missions", headers=headers,
                           json={"prompt": "Build an app for my solar business"})
    assert mission2.json()["brief"]["brain_mode"] == "heuristic"


def test_cost_cap_and_chat_and_tool_plan(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "api_key": "sk-test-secret-2",
        "base_url": "https://api.example.com/v1",
    })
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", _fake_transport(["Hello from brain"]))
    chat = client.post("/v1/ai/respond", headers=headers,
                       json={"messages": [{"role": "user", "content": "What is a webhook?"}]})
    assert chat.json() == {"response": "Hello from brain", "model_backed": True, "brain_mode": "llm",
                           "persisted": False, "conversation_id": None, "message_id": None, "skills_installed": []}

    plan_json = json.dumps({"proposals": [
        {"connection_id": "c1", "tool": "send", "arguments": {}, "reason": "notify"},
        {"connection_id": "nope", "tool": "evil", "arguments": {}, "reason": "x"},
    ]})
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", _fake_transport([plan_json]))
    plan = client.post("/v1/ai/tool-plan", headers=headers, json={
        "prompt": "notify customer",
        "tools": [{"connection_id": "c1", "name": "send", "read_only": False}],
    })
    assert plan.json()["brain_mode"] == "llm"
    assert len(plan.json()["proposals"]) == 1
    assert plan.json()["proposals"][0]["requires_approval"] is True

    # Cost cap: mission budget below one call's max_tokens blocks the call.
    monkeypatch.setenv("OAE_LLM_MAX_TOKENS_PER_MISSION", "10")
    monkeypatch.setenv("OAE_LLM_PROVIDER", "openai")
    monkeypatch.setenv("OAE_LLM_API_KEY", "sk-env")
    with pytest.raises(Exception, match="budget"):
        brain.brain_complete("tenant-x", "brief", [{"role": "user", "content": "hi"}],
                             max_tokens=1200, mission_id="m1")


def test_env_config_and_delete_byok(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    monkeypatch.setenv("OAE_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("OAE_LLM_API_KEY", "sk-env-secret")
    status = client.get("/v1/brain/status", headers=headers).json()
    assert status["brain_mode"] == "llm" and status["source"] == "env"
    client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "api_key": "sk-byok-secret-3",
        "base_url": "https://api.example.com/v1",
    })
    assert client.get("/v1/brain/status", headers=headers).json()["source"] == "byok"
    deleted = client.delete("/v1/brain/config", headers=headers)
    assert deleted.json()["source"] == "env"
