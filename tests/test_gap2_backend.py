"""Gap-2 backend fixes: inline iterate, critique skip, events heal,
slim mission payload, gzip/JSON errors, directory annotations/copy.

Live evidence behind these: an iterate stuck in "verifying" >10 min
behind the durable queue, and 70% of event polls truncated on a 12.8k
mission payload.
"""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from oae.api import llm_brain
from oae.api import prompt_missions as pm
from oae.api.app import app
from oae.mcp.tools import TOOLS


class _FakeGeneration:
    def run(self, root, *, name, description, **_kwargs):
        generated = Path(root) / "src"
        generated.mkdir(parents=True, exist_ok=True)
        (generated / "main.py").write_text("print('ready')\n", encoding="utf-8")
        (Path(root) / "README.md").write_text(f"# {name}\n", encoding="utf-8")
        return {"status": "production_candidate", "verified": True,
                "readiness_score": 92, "blockers": []}


def _client(tmp_path, monkeypatch):
    import oae.api.db as database

    database.settings.database_url = f"sqlite:///{tmp_path / 'oae.db'}"
    database.settings.workspace_root = str(tmp_path / "workspaces")
    database.settings.durable_jobs_enabled = False
    pm._ENSURED.clear()
    pm._EVENTS_DRAIN_LAST.clear()
    monkeypatch.setattr(pm, "VerticalSliceMission", lambda: _FakeGeneration())
    return TestClient(app, raise_server_exceptions=False)


def _ready_mission(client):
    created = client.post("/v1/tenants", json={"name": "Gap2 Tenant"})
    assert created.status_code == 201
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build a booking app for a solar business with quotes"},
    ).json()
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "preview_ready"
    return headers, approved.json()


def _stored(mission_id):
    from oae.api.db import db

    with db() as conn:
        row = conn.execute(
            "SELECT tenant_id FROM prompt_missions WHERE id=?",
            (mission_id,)).fetchone()
    return pm._get_mission(str(row[0]), mission_id)


def _prompt_jobs(client, headers):
    jobs = client.get("/v1/jobs", headers=headers).json()
    return [job for job in jobs if job["operation"] == "prompt_mission"]


# --- 1. Inline fast iterate -------------------------------------------------

def test_eligible_iterate_completes_inline_same_response(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)
    jobs_before = len(_prompt_jobs(client, headers))
    critique_calls = []
    monkeypatch.setattr(
        llm_brain, "brain_critique",
        lambda *a, **k: critique_calls.append(1) or {"brain_mode": "llm"})

    response = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers,
        json={"prompt": "Rename it to Sunbeam Solar and make it purple"})

    assert response.status_code == 200, response.text
    body = response.json()
    # Same response is already live: no queue, no polling round-trip.
    assert body["status"] == "preview_ready"
    assert body["terminal"] is True
    assert body["current_version"] == 2
    assert body["name"] == "Sunbeam Solar"
    assert body["live_url"]
    assert [s["status"] for s in body["stages"]] == ["completed"] * 5
    assert len(_prompt_jobs(client, headers)) == jobs_before  # nothing enqueued
    assert critique_calls == []  # critique skipped for pending_iteration


def test_ineligible_iterate_stays_queued(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)
    # Strip version history: no longer eligible for the inline path.
    stored = _stored(mission["id"])
    stored["evidence"].pop("versions", None)
    pm._save_mission(stored)

    enqueued = []
    monkeypatch.setattr(
        pm, "_enqueue_stage",
        lambda m, stage: enqueued.append(stage) or "job-1")
    response = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers,
        json={"prompt": "Make it teal please"})

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "building"
    assert enqueued == ["build"]


def test_inline_failure_resets_stage_and_falls_back_to_queue(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)

    def boom(_mission):
        raise RuntimeError("transient verify failure")

    enqueued = []
    monkeypatch.setattr(pm, "_run_verify", boom)
    monkeypatch.setattr(
        pm, "_enqueue_stage",
        lambda m, stage: enqueued.append(stage) or "job-1")
    response = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers,
        json={"prompt": "Make it orange please"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "verifying"  # active, not terminally failed
    verify = next(s for s in body["stages"] if s["id"] == "verify")
    assert verify["status"] == "pending"  # incomplete stage reset
    assert enqueued == ["verify"]


def test_inline_budget_exceeded_between_stages_falls_back(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)
    monkeypatch.setenv("OAE_INLINE_ITERATE_BUDGET_SECONDS", "0")
    enqueued = []
    monkeypatch.setattr(
        pm, "_enqueue_stage",
        lambda m, stage: enqueued.append(stage) or "job-1")
    response = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers,
        json={"prompt": "Make it gold please"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "verifying"
    stages = {s["id"]: s["status"] for s in body["stages"]}
    assert stages["build"] == "completed"  # first stage ran inline
    assert stages["verify"] == "pending"  # budget hit between stages
    assert enqueued == ["verify"]


# --- 2. Critique skipped for ANY pending_iteration verify -------------------

def test_critique_skipped_when_pending_iteration_verify_fails(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)
    stored = _stored(mission["id"])
    stored["evidence"]["pending_iteration"] = {"prompt": "x", "summary": "x"}
    stored["evidence"]["build"]["generation"]["verified"] = False
    critique_calls = []
    monkeypatch.setattr(
        llm_brain, "brain_critique",
        lambda *a, **k: critique_calls.append(1) or {"brain_mode": "llm"})

    evidence = pm._run_verify(stored)

    assert evidence["verified"] is False
    assert critique_calls == []
    critique = stored["evidence"]["verification"]["critique"]
    assert critique["brain_mode"] == "skipped_fast_iterate"
    assert critique["verdict"] == "needs_iteration"


# --- 3. Events poll heals + throttled drain nudge ---------------------------

def test_events_poll_heals_and_drain_nudge_throttled(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)
    stored = _stored(mission["id"])
    stored["status"] = "verifying"
    pm._save_mission(stored)

    heal_calls, drains = [], []
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_drain_durable", lambda: drains.append(1))
    real_watchdog = pm._watchdog

    def recording_watchdog(m, *, heal=False):
        heal_calls.append(heal)
        return {"state": "queued", "stale": False, "retry_available": False,
                "message": None, "seconds_waiting": 1}

    monkeypatch.setattr(pm, "_watchdog", recording_watchdog)
    for _ in range(2):
        response = client.get(
            f"/v1/prompt-missions/{mission['id']}/events", headers=headers)
        assert response.status_code == 200, response.text
    assert heal_calls and all(heal_calls)  # every active poll heals
    assert len(drains) == 1  # throttled: second poll inside window is quiet
    monkeypatch.setattr(pm, "_watchdog", real_watchdog)


# --- 4. Slim _public payload -------------------------------------------------

def test_public_payload_slim_and_ui_fields_kept():
    mission = {
        "id": "12345678-x", "tenant_id": "t1", "status": "preview_ready",
        "name": "Bakery", "prompt": "Build a bakery app",
        "brief": {"problem": "Orders", "core_workflows": ["Order"]},
        "plan": {"steps": [{"id": "build", "purpose": "Build it"}]},
        "workspace_id": "ws-1", "attempts": 0,
        "stages": [
            {"id": "build", "title": "Build", "status": "completed",
             "detail": "Built", "evidence": {
                 "summary": "Built", "file_count": 3,
                 "manifest_entries": [{"path": f"f{i}", "sha256": "x" * 64}
                                      for i in range(200)]}},
            {"id": "verify", "title": "Verify", "status": "completed",
             "detail": "Verified", "evidence": {
                 "summary": "Verified", "verified": True,
                 "checks": [{"id": "a", "passed": True},
                            {"id": "b", "passed": False}]}},
        ],
        "evidence": {
            "build": {"workspace_id": "ws-1", "file_count": 3,
                      "manifest_sha256": "abc",
                      "manifest_entries": [{"path": f"f{i}", "sha256": "x" * 64}
                                           for i in range(200)],
                      "generation": {"verified": True}},
            "verification": {"verified": True,
                             "checks": [{"id": "a", "passed": True}]},
            "preview": {"slug": "bakery-12345678",
                        "submission_catalog": {"Cake": 100}},
            "versions": [{"version": 1, "prompt": "Build", "summary": "Initial",
                          "sha256": "s", "html": "<html>secret</html>",
                          "submission_catalog": {"Cake": 100},
                          "created_at": "2026-12-21"}],
        },
    }
    public = pm._public(mission)
    blob = json.dumps(public)
    assert "manifest_entries" not in blob
    assert "secret" not in blob
    assert "submission_catalog" not in blob
    assert "versions" not in public["evidence"]  # sent once, top-level
    # UI fields preserved
    assert public["brief"]["problem"] == "Orders"
    assert public["plan"]["steps"][0]["id"] == "build"
    assert public["evidence"]["build"]["file_count"] == 3
    assert public["evidence"]["build"]["manifest_entry_count"] == 200
    assert public["evidence"]["verification"]["verified"] is True
    assert public["current_version"] == 1
    assert public["versions"][0]["summary"] == "Initial"
    assert public["live_url"] == "/apps/bakery-12345678"
    verify_stage = public["stages"][1]
    assert verify_stage["detail"] == "Verified"
    assert verify_stage["evidence"]["check_count"] == 2
    assert verify_stage["evidence"]["passed_count"] == 1
    assert verify_stage["evidence"]["failed_checks"] == ["b"]
    # Original mission untouched (still has server-side snapshots)
    assert mission["evidence"]["versions"][0]["html"]
    assert len(mission["evidence"]["build"]["manifest_entries"]) == 200
    assert len(blob) < 4000


# --- 5. GZip + JSON catch-all ------------------------------------------------

def test_gzip_and_json_error_envelope():
    client = TestClient(app, raise_server_exceptions=False)
    response = client.get("/documentation", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers.get("content-encoding") == "gzip"
    assert "20 tools" in response.text

    if not getattr(app.state, "_gap2_boom_route", False):
        app.state._gap2_boom_route = True

        @app.get("/v1/gap2-boom", include_in_schema=False)
        def _boom():
            raise ValueError("kaboom-secret-detail")

    response = client.get("/v1/gap2-boom", headers={"X-Request-ID": "req-gap2-1"})
    assert response.status_code == 503
    assert "application/json" in response.headers["content-type"]
    body = response.json()
    assert body["error"] == "service_unavailable"
    assert body["request_id"] == "req-gap2-1"
    assert response.headers["x-request-id"] == "req-gap2-1"
    assert "kaboom-secret-detail" not in response.text
    assert "<html" not in response.text.lower()

    # HTTPException keeps its status/detail (not swallowed by catch-all).
    response = client.get("/v1/oauth/clients")
    assert response.status_code == 401
    assert "detail" in response.json()


# --- 6. Directory ------------------------------------------------------------

def test_directory_privacy_documentation_annotations_logo():
    client = TestClient(app, raise_server_exceptions=False)
    privacy = client.get("/privacy").text
    assert "customer's name and phone number" in privacy
    assert "LLM provider" in privacy
    assert "More → Connected clients" in privacy
    assert "Advanced →" not in privacy

    support = client.get("/support").text
    assert "More → Connected clients" in support
    assert "Advanced →" not in support

    docs = client.get("/documentation").text
    for tool in TOOLS:
        assert tool["name"] in docs
    assert "Example prompts" in docs
    assert "consent screen" in docs
    assert "More → Connected clients" in docs

    by_name = {tool["name"]: tool["annotations"] for tool in TOOLS}
    assert by_name["oae_approve_authorization"]["destructiveHint"] is True
    assert by_name["oae_call_connected_tool"]["destructiveHint"] is True
    for name in ("oae_health", "oae_whoami", "oae_list_repositories",
                 "oae_list_missions", "oae_list_workspaces",
                 "oae_list_connected_tools"):
        assert by_name[name]["openWorldHint"] is False, name
    assert by_name["oae_analyze_repository"]["openWorldHint"] is True
    assert by_name["oae_call_connected_tool"]["openWorldHint"] is True

    logo = client.get("/logo.svg")
    assert logo.status_code == 200
    frontend_logo = (Path(__file__).resolve().parents[1]
                     / "frontend" / "logo.svg").read_text().strip()
    assert logo.text.strip() == frontend_logo


# --- Commerce defaults inferred, not blocking -------------------------------

def test_commerce_brief_defaults_not_blocking():
    from oae.core.product_builder import heuristic_product_brief

    for prompt in (
        "Build an online store",
        "Build a commerce app",
        "Build a shop for shoes",
        "Build a restaurant app",
        "Build a bakery app",
        "Build a fashion boutique",
    ):
        brief = heuristic_product_brief(prompt)
        commerce = brief["commerce"]
        assert brief["missing"] == [], prompt  # no questionnaire
        assert brief["build_ready"] is True, prompt
        assert commerce["blocking"] is False
        payment = commerce["payment"]
        assert payment["provider"] == "Paystack"
        assert payment["country"] == "Nigeria"
        assert payment["mode"] == "test"
        assert payment["live_charges"] is False
        assert "never" in payment["credentials"]
        zones = {z["id"]: z for z in commerce["shipping"]["zones"]}
        assert zones["lagos"]["eta"] == "Same/next day"
        assert zones["south_west"]["label"] == "South-West"
        assert zones["nationwide"]["fee_ngn"] > zones["lagos"]["fee_ngn"]
        assert zones["pickup"]["fee_ngn"] == 0
        assert commerce["shipping"]["free_shipping_threshold_ngn"] == 50000
        assert commerce["tax"]["rate_percent"] == 7.5
        assert "Nigeria" in commerce["tax"]["region_note"]
        privacy = commerce["privacy"]
        assert privacy["frameworks"] == ["NDPA", "GDPR"]
        assert "consent" in privacy["consent"].lower()
        assert privacy["retention"] and privacy["export_delete"]
        assert any("Paystack" in item for item in privacy["processors"])
        assert commerce["ui_mockups_generated_in_preview"] is True
        assert len(commerce["ui_mockups"]) >= 4

    clinic = heuristic_product_brief("Build a clinic app")
    assert not clinic.get("commerce")


def test_commerce_preview_mockups_checkout_and_evidence(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Commerce Tenant"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build an online store for my fashion label"},
    ).json()
    assert mission["brief"]["commerce"]["payment"]["provider"] == "Paystack"
    assert mission["brief"]["missing"] == []
    plan_stage = mission["stages"][0]
    assert plan_stage["evidence"]["commerce"]["payment_mode"] == "test"

    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.status_code == 200, approved.text
    body = approved.json()
    assert body["status"] == "preview_ready"
    commerce_evidence = body["evidence"]["commerce"]
    assert commerce_evidence["payment_provider"] == "Paystack"
    assert commerce_evidence["vat_rate_percent"] == 7.5
    assert body["evidence"]["verification"]["commerce"]["blocking"] is False
    checks = {c["id"]: c["passed"]
              for c in body["evidence"]["verification"]["checks"]}
    assert checks["commerce_defaults_inferred"] is True

    page = client.get(body["preview_path"]).text
    for needle in (
        "UI mockups", "Storefront", "Cart &amp; checkout", "Orders admin",
        "Paystack Nigeria", "test mode", "no live charge",
        "never in chat", "Lagos", "Same/next day", "South-West",
        "Nationwide", "Pickup", "VAT 7.5%", "NDPA", "GDPR",
        "privacyConsent", "shippingZone", "commerceBreakdown",
        "Free delivery on orders from ₦50,000",
    ):
        assert needle in page, needle
    assert page.lower().count("<script") == 1


def test_commerce_iterate_corrections_edit_defaults(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Commerce Edit Tenant"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build a bakery shop app"},
    ).json()
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.json()["status"] == "preview_ready"

    def iterate(prompt):
        response = client.post(
            f"/v1/prompt-missions/{mission['id']}/iterate",
            headers=headers, json={"prompt": prompt})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == "preview_ready", body
        return body

    body = iterate("Change Lagos shipping fee to ₦3,000")
    zones = {z["id"]: z for z in body["brief"]["commerce"]["shipping"]["zones"]}
    assert zones["lagos"]["fee_ngn"] == 3000
    assert zones["nationwide"]["fee_ngn"] == 7500  # other zones untouched

    body = iterate("Change nationwide delivery fee to 9000 and VAT rate to 10%")
    zones = {z["id"]: z for z in body["brief"]["commerce"]["shipping"]["zones"]}
    assert zones["nationwide"]["fee_ngn"] == 9000
    assert body["brief"]["commerce"]["tax"]["rate_percent"] == 10.0
    assert body["evidence"]["commerce"]["vat_rate_percent"] == 10.0

    body = iterate("Use Flutterwave as payment provider")
    commerce = body["brief"]["commerce"]
    assert commerce["payment"]["provider"] == "Flutterwave"
    assert commerce["payment"]["mode"] == "test"
    assert any("Flutterwave" in item
               for item in commerce["privacy"]["processors"])
    assert not any("Paystack" in item
                   for item in commerce["privacy"]["processors"])

    body = iterate("Set free shipping threshold to ₦75,000")
    assert (body["brief"]["commerce"]["shipping"]
            ["free_shipping_threshold_ngn"] == 75000)

    page = client.get(body["preview_path"]).text
    assert "Flutterwave Nigeria" in page
    assert "VAT 10%" in page
    assert "₦75,000" in page
    assert "Paystack" not in page



def test_combined_shipping_and_add_item_correction(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Combined Tenant"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build an online shop for my fashion business"}).json()
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.json()["status"] == "preview_ready"
    # Commerce defaults are in the first hosted build, not only after iterate.
    first_page = client.get(approved.json()["live_path"]).text
    assert "Paystack" in first_page and "VAT" in first_page
    r = client.post(
        f"/v1/prompt-missions/{mission['id']}/iterate", headers=headers,
        json={"prompt": "Change Lagos shipping fee to ₦3,000 and add Ankara Jacket for ₦45,000"})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "preview_ready"
    hosted = client.get(r.json()["live_path"])
    assert "Ankara Jacket" in hosted.text and "3,000" in hosted.text


def test_approve_is_idempotent_after_drop(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    headers, mission = _ready_mission(client)
    second = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert second.status_code == 200, second.text
    assert second.json()["id"] == mission["id"]


def test_first_build_approve_runs_inline_when_durable(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Inline Build Tenant"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build an online shop for my fashion business"},
    ).json()
    enqueued = []
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_enqueue_stage",
                        lambda m, stage: enqueued.append(stage) or "job")
    monkeypatch.setattr(pm, "_drain_durable", lambda: None)
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.status_code == 200, approved.text
    # Same response already live: no queue wait for the first build.
    assert approved.json()["status"] == "preview_ready"
    assert approved.json()["live_url"]
    assert enqueued == []


def test_first_build_inline_budget_falls_back_to_queue(tmp_path, monkeypatch):
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Inline Budget Tenant"})
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build an online shop for my fashion business"},
    ).json()
    enqueued = []
    monkeypatch.setenv("OAE_INLINE_BUILD_BUDGET_SECONDS", "0")
    monkeypatch.setattr(pm, "_durable", lambda: True)
    monkeypatch.setattr(pm, "_enqueue_stage",
                        lambda m, stage: enqueued.append(stage) or "job")
    monkeypatch.setattr(pm, "_drain_durable", lambda: None)
    approved = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={})
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "verifying"  # handed to queue
    assert enqueued == ["verify"]
