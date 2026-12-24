from oae.api.skills import registry, search_skills
from oae.mcp.tools import TOOLS


def test_all_skills_bundled_guidance_only():
    skills = registry()
    assert len(skills) >= 1105
    assert all(s["scripts_bundled"] is False for s in skills)
    assert all(s["sha256"] and s["provenance"] for s in skills)

def test_search_recommends_relevant():
    slugs = [s["slug"] for s in search_skills("build online shop for fashion business")]
    assert any("frontend" in s or "mobile" in s or "design" in s for s in slugs)

def test_mcp_skill_tools():
    names = {t["name"] for t in TOOLS}
    assert {"oae_list_skills", "oae_install_skill", "oae_recommend_skills"} <= names
    assert len(TOOLS) == 20

def test_skills_api_install_and_auto(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from uuid import uuid4

    from fastapi.testclient import TestClient

    from oae.api.app import app
    from oae.api.auth import create_principal_api_key
    from oae.api.config import settings
    from oae.api.db import db
    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/t.db")
    monkeypatch.setattr(settings, "durable_jobs_enabled", False)
    tenant_id = str(uuid4())
    with db() as conn:
        conn.execute("INSERT INTO tenants(id,name,created_at) VALUES(?,?,?)",
                     (tenant_id, "Skills", datetime.now(timezone.utc).isoformat()))
    key = create_principal_api_key(tenant_id, principal_id="owner-1",
                                   principal_role="owner").api_key
    h = {"Authorization": f"Bearer {key}"}
    with TestClient(app) as client:
        listed = client.get("/v1/skills?q=mobile", headers=h)
        assert listed.status_code == 200, listed.text
        assert listed.json()["count"] >= 1105
        rec = client.post("/v1/skills/recommend", headers=h, json={
            "prompt": "Build an online shop for my fashion business"})
        assert rec.status_code == 200, rec.text
        assert rec.json()["installed"]
        installed = client.get("/v1/skills/installed", headers=h)
        assert installed.json()["installed"]
        mission = client.post("/v1/prompt-missions", headers=h, json={
            "prompt": "Build a restaurant booking app"})
        assert mission.status_code in (200, 201), mission.text
        assert mission.json()["brief"]["skills_installed"]
