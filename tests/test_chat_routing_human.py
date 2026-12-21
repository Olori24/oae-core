"""CEO transcript regression: human chat routing, no questionnaire spam."""
from fastapi.testclient import TestClient

from oae.api import llm_brain as brain
from oae.api.app import app
from oae.api.llm_brain import _concise_reply, chat_intent
from oae.core.product_builder import detect_domain


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path}/oae.db"
    brain._ENSURED.clear()
    for name in ("OAE_LLM_PROVIDER", "OAE_LLM_API_KEY", "AI_GATEWAY_API_KEY",
                 "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", None)
    return TestClient(app)


def _send(client, headers, cid, content, mode="ask"):
    r = client.post(f"/v1/conversations/{cid}/messages", headers=headers,
                    json={"content": content, "mode": mode})
    assert r.status_code == 200, r.text
    return r.json()


def test_ceo_transcript_routing(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Routing Tenant"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    cid = client.post("/v1/conversations", headers=headers, json={}).json()["id"]

    r = _send(client, headers, cid, "Fix the authentication bug and verify the repair.")
    assert r["assistant_reply"]["intent"] == "repair"
    assert "governance" not in r["assistant_reply"]["content"].lower()

    r = _send(client, headers, cid, "Get to work", mode="plan")
    assert r["assistant_reply"]["intent"] == "continue"
    assert "authentication" in r["assistant_reply"]["objective"]
    assert r["assistant_reply"]["content"].startswith("On it")

    r = _send(client, headers, cid, "Go ahead", mode="execute")
    assert r["assistant_reply"]["intent"] == "continue"

    r = _send(client, headers, cid, "Hello", mode="execute")
    assert r["assistant_reply"]["intent"] == "greeting"
    assert r["assistant_reply"]["content"].startswith("Hello")

    r = _send(client, headers, cid, "Build a video streaming platform", mode="execute")
    assert r["assistant_reply"]["intent"] == "build"
    assert "Stream Studio" in r["assistant_reply"]["content"]
    assert "?" not in r["assistant_reply"]["content"]

    r = _send(client, headers, cid, "Build a GTA like game", mode="execute")
    assert r["assistant_reply"]["intent"] == "build"
    assert "City Rush" in r["assistant_reply"]["content"]

    r = _send(client, headers, cid, "What's going on with running task?")
    assert r["assistant_reply"]["intent"] == "status"
    assert len(r["assistant_reply"]["content"]) < 300
    assert r["assistant_reply"]["content"].count("?") == 0

    # ai/respond after conversation POST: same reply, never a second one.
    history = [{"role": m["role"], "content": m["content"]}
               for m in r["messages"]]
    reply = client.post("/v1/ai/respond", headers=headers,
                        json={"messages": history, "conversation_id": cid})
    assert reply.json()["deduplicated"] is True
    assert reply.json()["response"] == r["assistant_reply"]["content"]


def test_intents_and_domains():
    assert chat_intent("Hello") == "greeting"
    assert chat_intent("Get to work") == "continue"
    assert chat_intent("What's going on with running task?") == "status"
    assert detect_domain("Build a video streaming platform").key == "streaming"
    assert detect_domain("Build a GTA like game").key == "game"


def test_questionnaire_reply_replaced():
    bad = ("I need detail:\n1. Scope — full-stack or component?\n"
           "2. Technology preferences?\n3. Timeline & priorities?\n"
           "4. Constraints — DRM, budget?")
    out = _concise_reply(bad, "Build a video streaming platform", "en", [])
    assert "questionnaire" in out and out.count("?") == 0 and len(out) < 300


def test_frontend_no_internal_chips():
    js = open("frontend/command.js", encoding="utf-8").read()
    assert "oae-objective-card" not in js
    assert "ENGINEERING_TASK" not in js
    assert "substantive && mode" in js
