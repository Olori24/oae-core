"""Dropped-response smoothness: create/iterate retries never duplicate."""

from pathlib import Path

from fastapi.testclient import TestClient

from oae.api import prompt_missions as pm
from oae.api.app import app


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path / 'smooth.db'}"
    database.settings.workspace_root = str(tmp_path / "workspaces")
    database.settings.durable_jobs_enabled = False
    pm._ENSURED.clear()
    return TestClient(app)


def _headers(client):
    created = client.post("/v1/tenants", json={"name": "Smoothness Tenant"})
    assert created.status_code == 201
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


def test_create_retry_with_same_key_returns_same_mission(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _headers(client)
    body = {
        "prompt": "Build an online shop for my fashion business",
        "idempotency_key": "smooth-create-0001",
    }
    first = client.post("/v1/prompt-missions", headers=headers, json=body)
    assert first.status_code == 201, first.text
    retry = client.post("/v1/prompt-missions", headers=headers, json=body)
    assert retry.status_code == 201, retry.text
    assert retry.json()["id"] == first.json()["id"]
    listed = client.get("/v1/prompt-missions", headers=headers).json()
    assert len(listed) == 1
    events = client.get(
        f"/v1/prompt-missions/{first.json()['id']}/events", headers=headers
    ).json()
    assert [e["event_type"] for e in events["events"]] == [
        "mission.created", "plan.ready", "approval.requested",
    ]


def test_iterate_retry_with_same_key_does_not_double_apply(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers = _headers(client)
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build an online shop for my fashion business"},
    ).json()
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "preview_ready"
    body = {"prompt": "Add Ankara Jacket for ₦45,000",
            "idempotency_key": "smooth-iterate-0001"}
    first = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers, json=body
    )
    assert first.status_code == 200, first.text
    version = first.json()["current_version"]
    retry = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers, json=body
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["current_version"] == version
    assert "last_iterate_key" not in retry.json()["evidence"]


def test_frontend_iterate_and_create_are_retry_safe_with_room():
    js = Path("frontend/prompt-mission.js").read_text(encoding="utf-8")
    assert "idempotency_key: idempotencyKey()" in js
    assert "retrySafe: true, timeoutMs: 90000" in js  # iterate
    assert "retrySafe: true, timeoutMs: 60000" in js  # create/approve
    assert "oae-core-shell-v15" in Path("frontend/sw.js").read_text(encoding="utf-8")


def test_inline_budgets_return_before_client_timeouts(monkeypatch):
    monkeypatch.delenv("OAE_INLINE_BUILD_BUDGET_SECONDS", raising=False)
    monkeypatch.delenv("OAE_INLINE_ITERATE_BUDGET_SECONDS", raising=False)
    assert pm._inline_build_budget_seconds() == 12.0
    assert pm._inline_iterate_budget_seconds() == 10.0
