"""Prompt -> plan -> approve -> build -> verify -> deploy preview flow."""

import re
from pathlib import Path

from fastapi.testclient import TestClient

from oae.api import prompt_missions as pm
from oae.api.app import app


class FakeGeneration:
    verified = True

    def run(self, root, *, name, description, **_kwargs):
        generated = Path(root) / "src"
        generated.mkdir(parents=True, exist_ok=True)
        (generated / "main.py").write_text("print('ready')\n", encoding="utf-8")
        (Path(root) / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        return {
            "mission": name,
            "status": "production_candidate" if self.verified else "blocked",
            "verified": self.verified,
            "readiness_score": 92 if self.verified else 40,
            "blockers": [] if self.verified else ["verification failed"],
        }


def _client(tmp_path, monkeypatch, *, verified=True):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path / 'prompt-missions.db'}"
    database.settings.workspace_root = str(tmp_path / "workspaces")
    database.settings.durable_jobs_enabled = False
    pm._ENSURED.clear()
    fake = FakeGeneration()
    fake.verified = verified
    monkeypatch.setattr(pm, "VerticalSliceMission", lambda: fake)
    return TestClient(app), fake


def _tenant(client, name="Prompt Mission Tenant"):
    created = client.post("/v1/tenants", json={"name": name})
    assert created.status_code == 201
    return {"Authorization": f"Bearer {created.json()['api_key']}"}


def _create(client, headers, prompt="Build a booking app for a solar business with quotes"):
    response = client.post("/v1/prompt-missions", headers=headers, json={"prompt": prompt})
    assert response.status_code == 201, response.text
    return response.json()


def test_prompt_to_preview_full_flow(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    headers = _tenant(client)

    mission = _create(client, headers)
    assert mission["status"] == "awaiting_approval"
    assert mission["preview_url"] is None
    assert [stage["id"] for stage in mission["stages"]] == [
        "plan", "approval", "build", "verify", "deploy_preview",
    ]
    assert [stage["status"] for stage in mission["stages"]] == [
        "completed", "awaiting", "pending", "pending", "pending",
    ]
    assert mission["brief"]
    assert mission["plan"]["steps"]

    events = client.get(f"/v1/prompt-missions/{mission['id']}/events", headers=headers).json()
    assert [event["event_type"] for event in events["events"]] == [
        "mission.created", "plan.ready", "approval.requested",
    ]
    assert events["status"] == "awaiting_approval"
    assert events["terminal"] is False

    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    )
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "preview_ready"
    assert body["terminal"] is True
    assert [stage["status"] for stage in body["stages"]] == ["completed"] * 5
    assert body["preview_url"].endswith(body["preview_path"])
    assert body["evidence"]["build"]["file_count"] == 2
    assert body["evidence"]["build"]["manifest_sha256"]
    assert body["evidence"]["verification"]["verified"] is True
    assert all(check["passed"] for check in body["evidence"]["verification"]["checks"])
    assert body["evidence"]["preview"]["production_deployment"] is True
    gate = body["stages"][1]["evidence"]
    assert gate["decided_role"] == "owner"
    assert gate["self_approved"] is True  # recorded honestly, not hidden

    timeline = client.get(
        f"/v1/prompt-missions/{mission['id']}/events?after={events['cursor']}",
        headers=headers,
    ).json()
    types = [event["event_type"] for event in timeline["events"]]
    assert types[0] == "approval.approved"
    assert "stage.build.completed" in types
    assert "stage.verify.completed" in types
    assert "stage.deploy_preview.completed" in types
    assert types[-1] == "mission.preview_ready"
    assert timeline["terminal"] is True

    jobs = client.get("/v1/jobs", headers=headers).json()
    prompt_jobs = [job for job in jobs if job["operation"] == "prompt_mission"]
    assert len(prompt_jobs) == 3
    assert all(job["status"] == "completed" for job in prompt_jobs)
    assert {job["payload"]["stage"] for job in prompt_jobs} == {
        "build", "verify", "deploy_preview",
    }

    preview = client.get(body["preview_path"])
    assert preview.status_code == 200
    assert "not a production deployment" in preview.text
    assert body["name"] in preview.text
    assert "script-src 'unsafe-inline'" in preview.headers["content-security-policy"]
    assert preview.headers["x-robots-tag"] == "noindex, nofollow"
    assert client.get(f"/preview/{mission['id']}/deadbeef").status_code == 404

    # Re-approving is idempotent (dropped-response retry): same mission,
    # no second build.
    again = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    )
    assert again.status_code == 200
    assert again.json()["id"] == mission["id"]


def test_reject_starts_no_build_and_serves_no_preview(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    mission = _create(client, headers)

    rejected = client.post(
        f"/v1/prompt-missions/{mission['id']}/reject",
        headers=headers,
        json={"reason": "Plan is not ready"},
    )
    assert rejected.status_code == 200
    body = rejected.json()
    assert body["status"] == "rejected"
    assert body["preview_url"] is None
    assert body["stages"][2]["status"] == "pending"
    assert client.get(pm.preview_path(mission["id"])).status_code == 404
    jobs = client.get("/v1/jobs", headers=headers).json()
    assert [job for job in jobs if job["operation"] == "prompt_mission"] == []


def test_operator_cannot_approve_but_approver_can(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    owner = _tenant(client)

    def principal_key(role, principal_id):
        response = client.post(
            "/v1/principal-keys",
            headers=owner,
            json={"principal_role": role, "principal_id": principal_id},
        )
        assert response.status_code == 201, response.text
        return {"Authorization": f"Bearer {response.json()['api_key']}"}

    operator = principal_key("operator", "operator-1")
    approver = principal_key("approver", "approver-1")
    viewer = principal_key("viewer", "viewer-1")

    mission = _create(client, operator)
    assert client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=operator, json={}
    ).status_code == 403
    assert client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=viewer, json={}
    ).status_code == 403
    assert client.post(
        "/v1/prompt-missions", headers=viewer, json={"prompt": "Build a viewer product please"}
    ).status_code == 403

    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=approver, json={}
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "preview_ready"
    gate = approved.json()["stages"][1]["evidence"]
    assert gate["decided_by"] == "approver-1"
    assert gate["self_approved"] is False


def test_verification_failure_blocks_preview_then_retry_recovers(tmp_path, monkeypatch):
    client, fake = _client(tmp_path, monkeypatch, verified=False)
    headers = _tenant(client)
    mission = _create(client, headers)

    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    ).json()
    assert approved["status"] == "verification_failed"
    assert approved["preview_url"] is None
    assert approved["stages"][4]["status"] == "blocked"
    assert approved["evidence"]["verification"]["verified"] is False
    # Artifact was built but never deployed, so the signed URL serves nothing.
    assert client.get(pm.preview_path(mission["id"])).status_code == 404

    fake.verified = True
    retried = client.post(f"/v1/prompt-missions/{mission['id']}/retry", headers=headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()["status"] == "preview_ready"
    assert retried.json()["attempts"] == 1
    assert client.get(retried.json()["preview_path"]).status_code == 200


def test_tenant_isolation_and_auth(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    first = _tenant(client, "First Prompt Tenant")
    second = _tenant(client, "Second Prompt Tenant")
    mission = _create(client, first)

    assert client.get(f"/v1/prompt-missions/{mission['id']}", headers=second).status_code == 404
    assert client.get(
        f"/v1/prompt-missions/{mission['id']}/events", headers=second
    ).status_code == 404
    assert client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=second, json={}
    ).status_code == 404
    assert client.get("/v1/prompt-missions", headers=second).json() == []
    client.cookies.clear()
    assert client.post(
        "/v1/prompt-missions", json={"prompt": "Build something without a key please"}
    ).status_code == 401
    assert client.post(
        "/v1/prompt-missions", headers=first, json={"prompt": "short"}
    ).status_code == 422


def test_preview_escapes_prompt_html(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    mission = _create(
        client,
        headers,
        prompt="Build a shop <script>alert(1)</script> for selling solar kits online",
    )
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    ).json()
    assert approved["status"] == "preview_ready"
    preview = client.get(approved["preview_path"])
    # The raw prompt is private: it is not rendered on the public page at
    # all (escaped or otherwise); the subtitle is generated copy.
    assert "<script>alert(1)</script>" not in preview.text
    assert "alert(1)" not in preview.text
    assert "selling solar kits online" not in preview.text


def test_prompt_mission_ui_assets_are_referenced_and_served():
    client = TestClient(app)
    page = client.get("/")
    assert page.status_code == 200
    assert "/assets/prompt-mission.css" in page.text
    assert "/assets/prompt-mission.js" in page.text
    js = client.get("/assets/prompt-mission.js")
    assert js.status_code == 200
    assert "/v1/prompt-missions" in js.text
    assert "Approve &amp; build" in js.text
    css = client.get("/assets/prompt-mission.css")
    assert css.status_code == 200
    assert ".oae-pm-stages" in css.text


def test_hosted_live_url_public(tmp_path, monkeypatch):
    client, _fake = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    mission = _create(client, headers, "Build an app for my restaurant")
    approved = client.post(f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    body = approved.json()
    assert body["live_url"].endswith(body["live_path"])
    assert body["live_path"].startswith("/apps/")
    live = client.get(body["live_path"])
    assert live.status_code == 200
    assert "viewport" in live.text


def test_hosted_fallback_without_hosted_row(tmp_path, monkeypatch):
    """Older worker deployed artifact but no hosted_apps row: /apps/<slug>
    must self-heal. Regression: fallback JOINed FORCE-RLS prompt_missions
    with no tenant session, so it always 404ed in PostgreSQL."""
    client, _fake = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    mission = _create(client, headers, "Build an app for my restaurant")
    body = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    ).json()
    # Simulate older worker: remove hosted row, keep deployed artifact.
    from oae.api.db import db as _db
    with _db() as conn:
        conn.execute("DELETE FROM hosted_apps WHERE slug=?", (body["live_path"].rsplit("/", 1)[-1],))
    live = client.get(body["live_path"])
    assert live.status_code == 200
    assert "viewport" in live.text
    # Wildcard / malformed suffix must not match.
    assert client.get("/apps/restaurant-%25%25%25%25%25%25%25%25").status_code == 404
    assert client.get("/apps/restaurant-zzzzzzzz").status_code == 404


def test_connector_catalog_rendered_in_visible_advanced_bar():
    """Catalog must render in command.js Advanced tools bar, not only in the
    legacy workspace layout that command.js hides."""
    client = TestClient(app)
    js = client.get("/assets/command.js")
    assert js.status_code == 200
    assert "oae-tool-catalog" in js.text
    assert "/v1/tool-connections/catalog" in js.text
    assert "loadToolCatalog" in js.text
    css = client.get("/assets/command.css")
    assert ".oae-connector-card" in css.text


def test_generated_app_matches_domain_no_template_mismatch():
    cases = {
        "Build an app for my restaurant": ("Menu", "Kitchen queue", "solar"),
        "Build an app for my bakery": ("Today's bakes", "Pickup queue", "solar"),
        "Build an app for my solar business": ("Instant quote calculator", "Book an installation", "Kitchen"),
    }
    for prompt, (want, want2, banned) in cases.items():
        mission = {"prompt": prompt, "name": "X",
                   "brief": {"product_name": "X", "core_workflows": []}}
        page = pm.render_preview_html(mission, {})
        assert want in page and want2 in page
        assert banned.lower() not in page.lower()
        assert page.lower().count("<script") == 1


def test_solar_app_prices_in_naira_with_nonzero_initial_quote():
    """Solar must match bakery/restaurant: ₦ pricing, and the server-rendered
    first paint (static fetch / no-JS) shows the real default quote, not $0."""
    mission = {"prompt": "Build an app for my solar business", "name": "Solar",
               "brief": {"product_name": "Solar Booking Studio", "core_workflows": []}}
    page = pm.render_preview_html(mission, {})
    assert not re.search(r"\$[\d\"]", page)  # no dollar prices (JS $ helper aside)
    assert f"₦{pm._SOLAR_DEFAULT_QUOTE_NGN:,}" in page
    assert pm._SOLAR_DEFAULT_QUOTE_NGN > 0
    assert f"₦{pm._SOLAR_DEFAULT_SAVING_NGN:,}/year" in page
    assert f"+₦{pm._SOLAR_BATTERY_5KWH_NGN:,}" in page
    assert f"+₦{pm._SOLAR_BATTERY_10KWH_NGN:,}" in page
    assert 'id="statRevenue">₦0<' in page  # pipeline: honest zero, in naira
    # Calculator script uses the same constants as the initial quote.
    assert f"panels*{pm._SOLAR_PANEL_NGN}+size*{pm._SOLAR_SIZE_NGN_PER_M2}" in page
    assert "__PANEL_NGN__" not in page and "__SAVING_NGN__" not in page


def test_hosted_live_html_relabels_every_preview_marker():
    mission = {"prompt": "Build an app for my solar business", "name": "Solar",
               "brief": {"product_name": "Solar Booking Studio", "core_workflows": []}}
    live = pm._hosted_live_html(pm.render_preview_html(mission, {}))
    assert "GENERATED BY OAE · LIVE APP" in live
    assert "Live app — built with OAE" in live
    assert "WORKING PREVIEW" not in live
    assert "not a production deployment" not in live
    assert "OAE preview" not in live


def test_hosted_fallback_serves_live_label_not_preview(tmp_path, monkeypatch):
    """Self-heal fallback (hosted row missing, raw artifact served) must not
    leak the preview label on a public live URL."""
    client, _fake = _client(tmp_path, monkeypatch)
    headers = _tenant(client)
    mission = _create(client, headers, "Build an app for my solar business")
    body = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    ).json()
    from oae.api.db import db as _db
    with _db() as conn:
        conn.execute("DELETE FROM hosted_apps WHERE slug=?",
                     (body["live_path"].rsplit("/", 1)[-1],))
    live = client.get(body["live_path"])
    assert live.status_code == 200
    assert "GENERATED BY OAE · LIVE APP" in live.text
    assert "WORKING PREVIEW" not in live.text
    assert not re.search(r"\$[\d\"]", live.text)


def test_ensure_tables_never_runs_ddl_on_postgres(monkeypatch):
    """Worker regression: oae_worker is DML-only (no CREATE on schema
    public); runtime CREATE TABLE IF NOT EXISTS hosted_apps died with
    permission denied even when the table existed. PostgreSQL schema
    is migration-owned, so _ensure_tables must not touch the DB."""
    monkeypatch.setattr(pm.settings, "database_url", "postgresql://worker@db/main")
    assert pm.settings.database_backend == "postgres"

    def _forbidden(*_args, **_kwargs):
        raise AssertionError("runtime DDL/DB access on postgres")

    monkeypatch.setattr(pm, "db", _forbidden)
    pm._ensure_tables()  # must be a no-op, not permission denied
    assert not hasattr(pm, "_HOSTED_APPS_DDL")
    assert not hasattr(pm, "_POSTGRES_DDL")


def test_hosted_apps_migration_grants_worker_dml_not_ddl():
    from oae.api.migrations import migration_files

    sql = {path.name: path.read_text(encoding="utf-8") for path in migration_files()}
    hosted = sql["0109_hosted_apps_worker_grants.sql"]
    assert "CREATE TABLE IF NOT EXISTS hosted_apps" in hosted
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON" in hosted
    assert "hosted_apps, prompt_missions, prompt_mission_events" in hosted
    assert "TO oae_worker" in hosted
    assert "GRANT CREATE" not in hosted
    assert "oae_worker_access" in hosted
