"""Domain registry: every recognisable domain gets its own brief + app.

Regression suite for the CEO bug hunt: clinic/school/fashion/logistics
all rendered the generic booking scaffold named "New product" with no
currency, shared localStorage keys crashed across apps, substring
matching hijacked domains, explicit names were overwritten, verification
never checked the domain, deploy was not idempotent, and the raw prompt
was rendered as the public subtitle.
"""

import html as html_lib
import re

from fastapi.testclient import TestClient

from oae.api import prompt_missions as pm
from oae.api.app import app
from oae.core.product_builder import (
    DOMAIN_REGISTRY,
    detect_domain,
    extract_explicit_name,
    heuristic_product_brief,
)

DOMAIN_PROMPTS = {
    "clinic": "Build an app for my clinic so patients can book appointments",
    "school": "Build an app for my school for student enrolment and fees",
    "fashion": "Build an app for my fashion boutique",
    "shop": "Build an online shop app to sell products",
    "logistics": "Build a logistics app for parcel delivery",
    "salon": "Build an app for my salon for hair appointments",
    "gym": "Build an app for my gym for memberships",
    "pharmacy": "Build an app for my pharmacy",
    "real_estate": "Build a real estate app for property viewings",
    "farm": "Build an app for my farm to sell fresh produce",
    "church": "Build an app for my church for giving and events",
    "restaurant": "Build an app for my restaurant",
    "bakery": "Build an app for my bakery",
    "solar": "Build an app for my solar business",
    "streaming": "Build a video streaming platform",
    "game": "Build a GTA like game",
    "booking": "Build a booking app for appointments",
}

# Signature words that must never leak into another domain's app.
SIGNATURE_WORDS = {
    "clinic": "clinic", "school": "school", "fashion": "fashion",
    "logistics": "logistics", "salon": "salon", "gym": "gym",
    "pharmacy": "pharmacy", "farm": "farm", "church": "church",
    "restaurant": "kitchen", "solar": "solar",
}


def _mission(prompt, mission_id="12345678-aaaa-bbbb-cccc"):
    brief = heuristic_product_brief(prompt)
    return {
        "id": mission_id, "prompt": prompt, "name": brief["product_name"],
        "brief": brief,
    }


def test_domain_matrix_brief_and_app_match_prompt():
    assert set(DOMAIN_PROMPTS) == set(DOMAIN_REGISTRY)
    for key, prompt in DOMAIN_PROMPTS.items():
        spec = DOMAIN_REGISTRY[key]
        brief = heuristic_product_brief(prompt)
        assert brief["domain"] == key, prompt
        assert brief["product_name"] == spec.default_name, prompt
        assert brief["product_name"] != "New product"
        assert list(spec.users) == brief["users"]
        assert brief["core_workflows"], prompt
        assert brief["tagline"] == spec.tagline

        mission = _mission(prompt)
        page = pm.render_preview_html(mission, {})
        text = html_lib.unescape(page)
        assert pm._app_domain(mission) == key
        # Own catalogue, queue/admin desk and first item are rendered.
        assert spec.catalog_title in text, key
        assert spec.queue_title in text, key
        if spec.items:
            assert spec.items[0][0] in text, key
        # Naira pricing, never a bare generic booking form.
        assert "₦" in page, key
        assert not re.search(r"\$[\d\"]", page), key
        # No other domain's catalogue or signature word leaks in.
        for other in DOMAIN_REGISTRY.values():
            if other.key != key:
                assert other.catalog_title not in text, (key, other.key)
        for other_key, word in SIGNATURE_WORDS.items():
            if other_key != key:
                assert not re.search(rf"\b{word}\b", text, re.IGNORECASE), (key, word)
        # The raw prompt is private; the subtitle is generated copy.
        assert prompt not in page, key
        assert spec.tagline in text, key
        assert page.lower().count("<script") == 1, key
        # Verification agrees the artifact matches its domain.
        checks = {c["id"]: c["passed"] for c in pm._artifact_checks(mission, page)}
        assert all(checks.values()), (key, checks)


def test_domain_detection_word_boundaries_and_scoring():
    # Substrings must not hijack: workshop != shop, restore != store.
    assert detect_domain("Build an app for my workshop to restore furniture").key == "booking"
    assert heuristic_product_brief(
        "Build an app for my workshop to restore furniture"
    )["product_name"] == "New product"
    # Pharmacy is not a farm; a fashion shop is fashion; solar beats shop.
    assert detect_domain("Build an app for my pharmacy").key == "pharmacy"
    assert detect_domain("Build a fashion shop app").key == "fashion"
    assert detect_domain("Build a solar shop app").key == "solar"
    assert detect_domain("Build a restaurant delivery app").key == "restaurant"
    assert detect_domain("Build a clinic appointment booking app").key == "clinic"
    assert detect_domain("Build a food delivery app").key == "restaurant"
    # Brief/workflow text from another domain never decides the template.
    mission = {
        "id": "12345678-aaaa", "prompt": "Build an app for my restaurant",
        "name": "Restaurant Operations",
        "brief": {"product_name": "Restaurant Operations", "domain": "solar",
                  "core_workflows": ["Instant solar quote calculator"]},
    }
    page = pm.render_preview_html(mission, {})
    assert "Kitchen queue" in page
    assert "solar" not in page.lower()


def test_explicit_name_preserved_everywhere():
    prompt = "Build a clinic app called GlowCare Clinic for patients in Lagos"
    assert extract_explicit_name(prompt) == "GlowCare Clinic"
    brief = heuristic_product_brief(prompt)
    assert brief["product_name"] == "GlowCare Clinic"
    assert brief["domain"] == "clinic"
    assert pm._derive_name(prompt, {"product_name": "Clinic Care"}) == "GlowCare Clinic"
    mission = _mission(prompt)
    mission["name"] = "Clinic Care"  # stale/generic name heals on render
    page = pm.render_preview_html(mission, {})
    assert "<h1>GlowCare Clinic</h1>" in page
    assert prompt not in page

    quoted = 'Build an app for my church named "Grace Chapel" for giving'
    assert extract_explicit_name(quoted) == "Grace Chapel"
    assert heuristic_product_brief(quoted)["product_name"] == "Grace Chapel"


def test_storage_namespaced_per_app_with_schema_guard():
    first = _mission(DOMAIN_PROMPTS["clinic"], "11111111-aaaa")
    second = _mission(DOMAIN_PROMPTS["clinic"], "22222222-bbbb")
    page_first = pm.render_preview_html(first, {})
    page_second = pm.render_preview_html(second, {})
    key_first = pm._storage_key(first, pm._app_spec(first))
    key_second = pm._storage_key(second, pm._app_spec(second))
    assert key_first != key_second
    assert "11111111" in key_first and "clinic" in key_first
    assert key_first in page_first and key_second in page_second
    for page in (page_first, page_second):
        assert "oae.app.orders.v1" not in page
        assert "oae.app.bookings.v1" not in page
        # Schema guard: non-array / wrong-shape records are filtered out.
        assert "Array.isArray" in page
        assert ".filter(valid)" in page


def test_verification_rejects_wrong_domain_artifact():
    mission = _mission(DOMAIN_PROMPTS["clinic"])
    page = pm.render_preview_html(mission, {})
    tampered = page.replace("Clinic services", "Menu")
    checks = {c["id"]: c["passed"] for c in pm._artifact_checks(mission, tampered)}
    assert checks["domain_template_match"] is False
    leaked = page.replace("</main>", f"<p>{mission['prompt']}</p></main>")
    checks = {c["id"]: c["passed"] for c in pm._artifact_checks(mission, leaked)}
    assert checks["no_raw_prompt"] is False


def test_deploy_replay_is_idempotent_success(tmp_path, monkeypatch):
    import oae.api.db as database
    from oae.api.db import db as _db

    database.settings.database_url = f"sqlite:///{tmp_path / 'domain-apps.db'}"
    database.settings.workspace_root = str(tmp_path / "workspaces")
    database.settings.durable_jobs_enabled = False
    pm._ENSURED.clear()

    class FakeGeneration:
        def run(self, root, *, name, description, **_kwargs):
            from pathlib import Path

            generated = Path(root) / "src"
            generated.mkdir(parents=True, exist_ok=True)
            (generated / "main.py").write_text("print('ready')\n", encoding="utf-8")
            return {"status": "production_candidate", "verified": True,
                    "readiness_score": 92, "blockers": []}

    monkeypatch.setattr(pm, "VerticalSliceMission", lambda: FakeGeneration())
    client = TestClient(app)
    tenant = client.post("/v1/tenants", json={"name": "Domain Apps Tenant"})
    headers = {"Authorization": f"Bearer {tenant.json()['api_key']}"}
    mission = client.post(
        "/v1/prompt-missions", headers=headers,
        json={"prompt": "Build a clinic app called GlowCare Clinic for patients"},
    ).json()
    assert mission["name"] == "GlowCare Clinic"
    assert mission["brief"]["domain"] == "clinic"
    body = client.post(
        f"/v1/prompt-missions/{mission['id']}/approve", headers=headers, json={}
    ).json()
    assert body["status"] == "preview_ready", body
    live = client.get(body["live_path"])
    assert live.status_code == 200
    assert "Clinic services" in live.text
    assert "₦" in live.text
    assert "Build a clinic app called" not in live.text

    # Crash-replay: artifact already deployed, hosted row lost. Re-running
    # deploy must succeed (and heal the hosted row), not fail the job.
    with _db() as conn:
        tenant_id = conn.execute(
            "SELECT tenant_id FROM prompt_missions WHERE id=?", (mission["id"],)
        ).fetchone()[0]
        conn.execute("DELETE FROM hosted_apps WHERE mission_id=?", (mission["id"],))
    record = pm._get_mission(str(tenant_id), mission["id"])
    replay = pm._run_deploy_preview(record)
    assert replay["already_deployed"] is True
    assert replay["live_path"] == body["live_path"]
    again = pm._run_deploy_preview(record)
    assert again["already_deployed"] is True
    assert client.get(body["live_path"]).status_code == 200
    # Stage-level replay is also a no-op success.
    stage_replay = pm.execute_stage(str(tenant_id), mission["id"], "deploy_preview")
    assert stage_replay["already_completed"] is True
