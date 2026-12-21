"""Chat brain slice: persisted replies, intent gate, BYOK probe, preview tokens."""
import time

import pytest
from fastapi.testclient import TestClient

from oae.api import llm_brain as brain
from oae.api import prompt_missions as pm
from oae.api.app import app
from oae.core.llm_providers import LLMUnavailable
from oae.core.product_builder import heuristic_product_brief


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path / 'chat-brain.db'}"
    brain._ENSURED.clear()
    for name in ("OAE_LLM_PROVIDER", "OAE_LLM_API_KEY", "AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", None)
    monkeypatch.setattr(brain, "validate_public_url", lambda url: url)
    return TestClient(app)


def _tenant(client, name="Chat Tenant"):
    created = client.post("/v1/tenants", json={"name": name})
    assert created.status_code == 201, created.text
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


def test_assistant_reply_persisted_and_no_canned_ack(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    conversation = client.post("/v1/conversations", headers=headers, json={}).json()
    cid = conversation["id"]

    sent = client.post(f"/v1/conversations/{cid}/messages", headers=headers,
                       json={"content": "Hello there my friend", "mode": "ask"})
    assert sent.status_code == 200, sent.text
    messages = sent.json()["messages"]
    # POSTing a message answers it: welcome + user + persisted reply,
    # no canned engineering ack. Greeting intent, not engineering_task.
    assert not any(m["message_type"] == "engineering_ack" for m in messages)
    assert [m["role"] for m in messages] == ["assistant", "user", "assistant"]
    assert messages[1]["metadata"]["objective"]["intent"] == "greeting"
    assert sent.json()["assistant_reply"]["message_id"] == messages[2]["id"]
    assert messages[2]["content"].startswith("Hello!")

    # Current frontend shape: no conversation_id, history from the conversation.
    history = [{"role": m["role"], "content": m["content"]} for m in messages]
    reply = client.post("/v1/ai/respond", headers=headers, json={"messages": history})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["persisted"] is True
    assert body["conversation_id"] == cid
    assert body["message_id"]
    # Greeting is greeted, not turned into a product brief.
    assert body["response"].startswith("Hello!")

    reloaded = client.get(f"/v1/conversations/{cid}", headers=headers).json()
    replies = [m for m in reloaded["messages"] if m["message_type"] == "ai_reply"]
    assert len(replies) == 1
    assert replies[0]["content"] == body["response"]
    assert replies[0]["metadata"]["brain_mode"] == "heuristic"

    # A retried respond call does not duplicate the stored reply.
    retry = client.post("/v1/ai/respond", headers=headers, json={"messages": history})
    assert retry.json()["persisted"] is True
    reloaded = client.get(f"/v1/conversations/{cid}", headers=headers).json()
    assert len([m for m in reloaded["messages"] if m["message_type"] == "ai_reply"]) == 1


def test_respond_explicit_conversation_and_standalone(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    other = _tenant(client, "Other Tenant")
    cid = client.post("/v1/conversations", headers=headers, json={}).json()["id"]
    client.post(f"/v1/conversations/{cid}/messages", headers=headers,
                json={"content": "Build a booking app for my salon", "mode": "ask"})

    reply = client.post("/v1/ai/respond", headers=headers, json={
        "conversation_id": cid,
        "messages": [{"role": "user", "content": "Build a booking app for my salon"}],
    })
    assert reply.json()["persisted"] is True
    assert reply.json()["conversation_id"] == cid

    # Another tenant cannot persist into (or probe) this conversation.
    denied = client.post("/v1/ai/respond", headers=other, json={
        "conversation_id": cid,
        "messages": [{"role": "user", "content": "hello"}],
    })
    assert denied.status_code == 404

    # Standalone respond with no matching conversation stays stateless.
    standalone = client.post("/v1/ai/respond", headers=headers, json={
        "messages": [{"role": "user", "content": "a message never sent to a conversation"}],
    })
    assert standalone.status_code == 200
    assert standalone.json()["persisted"] is False
    assert standalone.json()["conversation_id"] is None


@pytest.mark.parametrize("text,intent", [
    ("Hello there my friend", "greeting"),
    ("Good morning everyone", "greeting"),
    ("Hi, build me a bakery app", "build"),
    ("What is OAE and how does it work?", "question"),
    ("Explain how payments work please", "question"),
    ("How do I build an app?", "question"),
    ("Should I build an app or a website?", "question"),
    ("Can you build me an app for my shop?", "build"),
    ("Don't build anything yet, just explain the idea", "negated"),
    ("Please do not build this now", "negated"),
    ("Build an app for my solar business", "build"),
    ("solar booking app for customers", "build"),
    ("I need a website for my restaurant", "build"),
    ("thanks a lot for your help", "chat"),
    ("the meeting moved to tomorrow afternoon", "chat"),
])
def test_chat_intent_gate(text, intent):
    assert brain.chat_intent(text) == intent


def test_heuristic_replies_respect_intent_and_language():
    greeting = brain._heuristic_reply("Hello there my friend", "en")
    assert greeting.startswith("Hello!")
    assert "Core workflows" not in greeting

    question = brain._heuristic_reply("What is OAE and how does it work?", "en")
    assert "can't answer general questions" in question
    assert "Core workflows" not in question

    negated = brain._heuristic_reply("Don't build anything yet please", "en")
    assert "won't build" in negated

    french = brain._heuristic_reply("Bonjour, comment ça va ?", "fr")
    assert "Bonjour" in french or "modèle" in french
    assert "Heuristic mode" not in french

    # Language reaches the brief itself, not just the framing text.
    yoruba = brain._heuristic_reply("Build a school management app", "yo")
    assert "Báyìí ni mo ṣe lóye rẹ̀" in yoruba
    assert "Heuristic mode" not in yoruba


def test_payments_word_boundary():
    # company/paper/coffee contain pay/fee substrings; office is no checkout domain
    brief = heuristic_product_brief("Build a company paper tracker for our coffee office")
    assert brief["payments"] is False
    assert not any("Payments" in w for w in brief["core_workflows"])

    brief = heuristic_product_brief("Build a school app with fee payment for parents")
    assert brief["payments"] is True
    assert any("Payments" in w for w in brief["core_workflows"])


def test_byok_bad_key_rejected_and_not_saved(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)

    def rejecting_transport(url, headers_, payload, timeout):
        raise LLMUnavailable("unavailable", status_code=401)

    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", rejecting_transport)
    put = client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "api_key": "sk-definitely-bad-key",
        "base_url": "https://api.example.com/v1",
    })
    assert put.status_code == 422, put.text
    assert "rejected this API key" in put.json()["detail"]
    assert "sk-definitely-bad-key" not in put.text
    # Nothing saved: status stays honestly heuristic.
    status = client.get("/v1/brain/status", headers=headers).json()
    assert status["brain_mode"] == "heuristic"


def test_byok_unverifiable_key_saved_with_honest_status(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)

    def down_transport(url, headers_, payload, timeout):
        raise LLMUnavailable("unavailable")  # no HTTP status: inconclusive

    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", down_transport)
    put = client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "api_key": "sk-maybe-valid-key",
        "base_url": "https://api.example.com/v1",
    })
    assert put.status_code == 200, put.text
    assert put.json()["verified"] is False
    assert put.json()["verification"] == "unverified"

    status = client.get("/v1/brain/status", headers=headers).json()
    assert status["brain_mode"] == "llm"
    assert status["verified"] is False
    assert status["last_call_status"] == "unavailable"
    assert "did not succeed" in status["detail"]


def test_preview_token_v2_expiry_and_legacy_grace(monkeypatch):
    token = pm._preview_token("mission-1")
    assert token.startswith("v2.")
    assert pm._preview_token_valid("mission-1", token)
    assert not pm._preview_token_valid("mission-2", token)
    assert not pm._preview_token_valid("mission-1", token[:-1] + "0")

    expired = pm._preview_token("mission-1", expires_at=int(time.time()) - 10)
    assert not pm._preview_token_valid("mission-1", expired)

    # Links issued before v2 keep working during the grace period...
    legacy = pm._legacy_preview_token("mission-1")
    monkeypatch.delenv("OAE_PREVIEW_LEGACY_GRACE_UNTIL", raising=False)
    assert pm._preview_token_valid("mission-1", legacy)
    # ...until the operator ends it.
    monkeypatch.setenv("OAE_PREVIEW_LEGACY_GRACE_UNTIL", str(int(time.time()) - 10))
    assert not pm._preview_token_valid("mission-1", legacy)
    assert pm._preview_token_valid("mission-1", token)


def test_groq_403_model_blocked_falls_back_and_saves(tmp_path, monkeypatch):
    """Simulated CEO case: gpt-oss-120b 403 (model blocked), sibling works."""
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    seen = []

    def transport(url, headers_, payload, timeout):
        seen.append(payload["model"])
        assert headers_["Authorization"].startswith("Bearer ")
        if payload["model"] == "openai/gpt-oss-120b":
            raise LLMUnavailable(
                "unavailable", status_code=403,
                provider_detail="The model `openai/gpt-oss-120b` is blocked "
                                "at the organization level.",
                provider_code="model_blocked")
        return {"choices": [{"message": {"content": "OK"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 1}}

    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", transport)
    put = client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "api_key": "gsk_" + "test_key_1234567890",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
    })
    assert put.status_code == 200, put.text
    body = put.json()
    assert body["verified"] is True
    assert body["model"] == "openai/gpt-oss-20b"
    assert "switched" in body["detail"]
    assert seen == ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]


def test_groq_403_all_models_surfaces_safe_detail_and_guide(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _tenant(client)

    def transport(url, headers_, payload, timeout):
        raise LLMUnavailable(
            "unavailable", status_code=403,
            provider_detail="The model is blocked at the project level.",
            provider_code="model_blocked")

    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", transport)
    put = client.put("/v1/brain/config", headers=headers, json={
        "provider": "openai", "api_key": "gsk_" + "test_key_1234567890",
        "base_url": "https://api.groq.com/openai/v1",
        "model": "openai/gpt-oss-120b",
    })
    assert put.status_code == 422, put.text
    detail = put.json()["detail"]
    assert "blocked at the project level" in detail
    assert "Settings" in detail and "Limits" in detail
    assert "gsk_" + "test_key" not in put.text
    assert client.get("/v1/brain/status", headers=headers).json()["brain_mode"] == "heuristic"


def test_provider_error_detail_sanitised():
    from oae.core.llm_providers import _safe_provider_error
    detail, code = _safe_provider_error(
        ('{"error":{"message":"bad key ' + "gsk_" + 'abcdefgh12345678 rejected","code":"invalid_api_key"}}').encode())
    assert code == "invalid_api_key"
    assert "gsk_" + "abcdefgh" not in detail
    detail, code = _safe_provider_error(b"<html>Attention Required! Cloudflare</html>")
    assert code == "edge_blocked"
