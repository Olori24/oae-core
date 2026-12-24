"""End-to-end API flow verification.

The SQLite test exercises the full control-plane surface that the local
runtime supports. The PostgreSQL test exercises the governed runtime
(worker authorization approve/reject) and is skipped unless
OAE_POSTGRES_TEST_URL is set, matching the existing integration fixture.
The same flows run against a real booted server via scripts/e2e_smoke.py.
"""

import pytest
from fastapi.testclient import TestClient

from oae.api import auth as auth_module
from oae.api import db as database
from oae.api.app import app


def _tenant(client: TestClient, name: str) -> dict:
    response = client.post("/v1/tenants", json={"name": name})
    assert response.status_code == 201, response.text
    return response.json()


def _headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}"}


def _principal_key(client: TestClient, owner: dict, role: str) -> dict:
    response = client.post(
        "/v1/principal-keys",
        headers=owner,
        json={"principal_role": role, "principal_id": f"e2e-{role}"},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_e2e_core_flows_on_sqlite(tmp_path, monkeypatch):
    database_url = f"sqlite:///{tmp_path / 'e2e.db'}"
    monkeypatch.setattr(database.settings, "database_url", database_url)
    monkeypatch.setattr(auth_module.settings, "database_url", database_url)
    client = TestClient(app)

    # Health + frontend UI routes.
    assert client.get("/health").json()["status"] == "ok"
    landing = client.get("/")
    assert landing.status_code == 200
    assert "Create workspace" in landing.text
    for asset in ("/assets/app.css", "/assets/app.js", "/assets/command.js",
                  "/manifest.webmanifest", "/sw.js", "/openapi.json"):
        assert client.get(asset).status_code == 200, asset

    # Tenant creation, identity, unauthenticated rejection.
    tenant = _tenant(client, "E2E Tenant")
    owner = _headers(tenant["api_key"])
    assert client.get("/v1/me", headers=owner).json()["name"] == "E2E Tenant"
    client.cookies.clear()  # tenant creation sets session cookie
    assert client.get("/v1/me").status_code == 401
    other = _headers(_tenant(client, "E2E Other")["api_key"])

    # Principal keys and role enforcement.
    operator = _headers(_principal_key(client, owner, "operator")["api_key"])
    viewer_key = _principal_key(client, owner, "viewer")
    viewer = _headers(viewer_key["api_key"])
    assert client.post(
        "/v1/jobs", headers=viewer,
        json={"operation": "review", "payload": {"findings": []}},
    ).status_code == 403

    # Repository registration, revision pinning, tenant isolation.
    repository = client.post(
        "/v1/repositories", headers=owner,
        json={"provider": "github", "external_id": "Olori24/oae-core",
              "clone_url": "https://github.com/Olori24/oae-core.git"},
    )
    assert repository.status_code == 201, repository.text
    repository_id = repository.json()["id"]
    revision = client.post(
        f"/v1/repositories/{repository_id}/revisions", headers=owner,
        json={"commit_sha": "a" * 40, "branch_name": "main"},
    )
    assert revision.status_code == 201, revision.text
    assert client.post(
        f"/v1/repositories/{repository_id}/revisions", headers=other,
        json={"commit_sha": "b" * 40},
    ).status_code == 404

    # Mission jobs run to completion.
    for operation, payload in (
        ("review", {"findings": ["e2e"]}),
        ("verify", {"success": True, "checks": ["e2e"]}),
    ):
        created = client.post(
            "/v1/jobs", headers=operator,
            json={"operation": operation, "payload": payload},
        )
        assert created.status_code == 202, created.text
        fetched = client.get(f"/v1/jobs/{created.json()['id']}", headers=operator)
        assert fetched.json()["status"] == "completed", fetched.text
        assert client.get(
            f"/v1/jobs/{created.json()['id']}", headers=other
        ).status_code == 404

    # Conversation mission + plan.
    conversation = client.post(
        "/v1/conversations", headers=operator,
        json={"title": "E2E mission", "mode": "execute"},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]
    assert client.post(
        f"/v1/conversations/{conversation_id}/messages", headers=operator,
        json={"content": "Build a school attendance app", "mode": "execute"},
    ).status_code == 200
    plan = client.post(
        f"/v1/conversations/{conversation_id}/plan", headers=operator, json={}
    )
    assert plan.status_code == 200 and plan.json()["status"] == "planned"

    # Continuity surface.
    project = client.post("/v1/projects", headers=operator, json={"name": "E2E"})
    assert project.status_code == 201, project.text
    project_id = project.json()["id"]
    assert client.post(
        "/v1/memory", headers=operator,
        json={"category": "project", "content": "E2E record", "project_id": project_id},
    ).status_code == 201
    assert client.post(
        "/v1/tasks", headers=operator,
        json={"project_id": project_id, "title": "E2E task"},
    ).status_code == 201
    run = client.post(
        "/v1/runs", headers=operator,
        json={"project_id": project_id, "objective": "E2E",
              "idempotency_key": "e2e-run-0001"},
    )
    assert run.status_code == 201, run.text
    assert client.post(
        f"/v1/runs/{run.json()['id']}/checkpoints", headers=operator,
        json={"label": "e2e", "status": "running"},
    ).status_code == 201

    # Governed runtime is PostgreSQL-only: SQLite must fail closed with 503,
    # and the reject route must exist (not 404/405).
    assert client.post(
        "/v1/worker-authorizations", headers=operator,
        json={"operation": "build", "scope": {}},
    ).status_code == 503
    approver = _headers(_principal_key(client, owner, "approver")["api_key"])
    assert client.post(
        "/v1/worker-authorizations/some-id/reject", headers=approver, json={}
    ).status_code == 503
    assert client.post(
        f"/v1/conversations/{conversation_id}/authorization/some-id/reject",
        headers=approver,
    ).status_code == 503

    # Principal key revocation takes effect immediately.
    assert client.post(
        f"/v1/principal-keys/{viewer_key['id']}/revoke", headers=owner
    ).status_code == 204
    assert client.get("/v1/me", headers=viewer).status_code == 401

    # History lifecycle including DELETE.
    assert client.get("/v1/history/conversations", headers=operator).status_code == 200
    assert client.delete(
        f"/v1/history/conversations/{conversation_id}", headers=operator
    ).status_code == 204


@pytest.mark.postgres_integration
def test_e2e_governance_approve_and_reject_on_postgres(postgres_schema):
    client = TestClient(app)
    tenant = _tenant(client, "E2E Governance Tenant")
    owner = _headers(tenant["api_key"])
    operator = _headers(_principal_key(client, owner, "operator")["api_key"])
    approver = _headers(_principal_key(client, owner, "approver")["api_key"])

    requested = client.post(
        "/v1/worker-authorizations", headers=operator,
        json={"operation": "build", "scope": {"e2e": "approve"},
              "expires_in_seconds": 3600},
    )
    assert requested.status_code == 202, requested.text
    authorization_id = requested.json()["id"]
    assert requested.json()["status"] == "pending"

    # The requester role cannot decide its own request.
    assert client.post(
        f"/v1/worker-authorizations/{authorization_id}/approve",
        headers=operator, json={},
    ).status_code == 403

    approved = client.post(
        f"/v1/worker-authorizations/{authorization_id}/approve",
        headers=approver, json={"decision_reason_redacted": "e2e approval"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"

    second = client.post(
        "/v1/worker-authorizations", headers=operator,
        json={"operation": "build", "scope": {"e2e": "reject"},
              "expires_in_seconds": 3600},
    )
    assert second.status_code == 202, second.text
    second_id = second.json()["id"]
    rejected = client.post(
        f"/v1/worker-authorizations/{second_id}/reject",
        headers=approver, json={"decision_reason_redacted": "e2e rejection"},
    )
    assert rejected.status_code == 200, rejected.text
    assert rejected.json()["status"] == "rejected"
    fetched = client.get(f"/v1/worker-authorizations/{second_id}", headers=owner)
    assert fetched.json()["status"] == "rejected"

    # A rejected authorization cannot authorize a build job.
    assert client.post(
        "/v1/jobs", headers=operator,
        json={"operation": "build", "payload": {"stage": "plan"},
              "authorization_id": second_id},
    ).status_code == 403

    revoked = client.post(
        f"/v1/worker-authorizations/{authorization_id}/revoke", headers=approver
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked"
