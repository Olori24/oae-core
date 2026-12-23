"""Persistent iterative prompting + GitHub OAuth config diagnosis.

CEO: GitHub not authenticating (live: incorrect_client_credentials --
catalog said available, token exchange always died), and OAE must be
persistent: prompt corrections until complete, same app/URL, versions.
"""

from fastapi.testclient import TestClient

from oae.api import prompt_missions as pm
from oae.api import tool_connections as tc
from oae.api.app import app


def _tenant(client, name="iterate-test"):
    r = client.post("/v1/tenants", json={"name": name})
    assert r.status_code == 201, r.text
    return {"Authorization": f"Bearer {r.json()['api_key']}"}


def _build(client, headers, prompt="Build an app for my bakery"):
    r = client.post("/v1/prompt-missions", headers=headers, json={"prompt": prompt})
    assert r.status_code == 201, r.text
    mission = r.json()
    r = client.post(f"/v1/prompt-missions/{mission['id']}/approve",
                    headers=headers, json={})
    assert r.status_code == 200, r.text
    # SQLite/dev: stages run inline via drain on poll
    for _ in range(30):
        r = client.get(f"/v1/prompt-missions/{mission['id']}", headers=headers)
        if r.json()["status"] in ("preview_ready", "failed", "verification_failed"):
            break
    return r.json()


def test_correction_intents_render():
    m = {"id": "12345678-x", "prompt": "Build an app for my bakery",
         "name": "Bakery Orders", "brief": {"domain": "bakery"}, "evidence": {}}
    assert "Sourdough" in pm.apply_correction(m, "Add Sourdough Loaf for ₦4,500")
    pm.apply_correction(m, "Rename it to Sunrise Bakery and make it purple")
    assert m["name"] == "Sunrise Bakery"
    page = pm.render_preview_html(m, {"file_count": 3, "generation": {}})
    assert "Sourdough Loaf" in page and "₦4,500" in page
    assert "Sunrise Bakery" in page and "#b388ff" in page
    # Raw correction prompts are owner-private: never on the hosted page.
    assert "Updates you asked for" not in page
    assert "Rename it to Sunrise Bakery" not in page


def test_iterate_three_corrections_same_url_versions_rollback():
    client = TestClient(app)
    headers = _tenant(client)
    mission = _build(client, headers)
    assert mission["status"] == "preview_ready", mission
    live = mission["live_path"]
    assert mission["current_version"] == 1
    assert "html" not in str(mission["versions"])

    for prompt, marker in [
        ("Add Sourdough Loaf for ₦4,500", "Sourdough Loaf"),
        ("Rename it to Sunrise Bakery", "Sunrise Bakery"),
        ("Make it purple and add announcement: Open Sundays", "Open Sundays"),
    ]:
        r = client.post(f"/v1/prompt-missions/{mission['id']}/iterate",
                        headers=headers, json={"prompt": prompt})
        assert r.status_code == 200, r.text
        for _ in range(30):
            r = client.get(f"/v1/prompt-missions/{mission['id']}", headers=headers)
            if r.json()["status"] in ("preview_ready", "failed", "verification_failed"):
                break
        mission = r.json()
        assert mission["status"] == "preview_ready", mission
        assert mission["live_path"] == live  # same URL, even after rename
        page = client.get(live)
        assert page.status_code == 200 and marker in page.text

    assert mission["current_version"] == 4
    assert [v["version"] for v in mission["versions"]] == [1, 2, 3, 4]

    # Persistence: fresh client, same workspace key (reload/device)
    client2 = TestClient(app)
    r = client2.get("/v1/prompt-missions?limit=1", headers=headers)
    assert r.json()[0]["id"] == mission["id"]
    assert r.json()[0]["current_version"] == 4

    # Rollback to v1 at same URL
    r = client.post(f"/v1/prompt-missions/{mission['id']}/rollback",
                    headers=headers, json={"version": 1})
    assert r.status_code == 200, r.text
    page = client.get(live)
    assert "Sourdough Loaf" not in page.text
    assert r.json()["current_version"] == 5


def test_github_diagnose_incorrect_secret_blocks_start(monkeypatch):
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "Ov23test")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", '"wrong-secret"')
    tc._OAUTH_PROBE_CACHE.clear()

    class Resp:
        status_code = 200
        content = b"{}"
        def json(self):
            return {"error": "incorrect_client_credentials",
                    "error_description": "The client_id and/or client_secret passed are incorrect."}

    class FakeClient:
        def __init__(self, *a, **k): pass
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def post(self, *a, **k): return Resp()

    monkeypatch.setattr(tc.httpx, "Client", FakeClient)
    # quoted env paste is stripped
    assert tc.oauth_config("github")["client_secret"] == "wrong-secret"
    diag = tc.oauth_diagnose("github")
    assert diag["config_ok"] is False
    assert "rotate" in diag["reason"] or "fresh secret" in diag["reason"]
    assert "wrong-secret" not in diag["reason"]

    client = TestClient(app)
    headers = _tenant(client, "gh-diag-test")
    r = client.post("/v1/tool-connections/oauth/github/start",
                    headers=headers, json={"name": "github"})
    assert r.status_code == 503
    assert "secret" in r.json()["detail"]
    r = client.get("/v1/tool-connections/oauth/github/diagnose", headers=headers)
    assert r.status_code == 200 and r.json()["config_ok"] is False
    tc._OAUTH_PROBE_CACHE.clear()


def test_vercel_diagnose_names_missing_env_piece(monkeypatch):
    from oae.api import tool_connections as tc
    monkeypatch.setenv("VERCEL_OAUTH_CLIENT_ID", "cid")
    monkeypatch.delenv("VERCEL_OAUTH_CLIENT_SECRET", raising=False)
    diag = tc.oauth_diagnose("vercel")
    assert diag["configured"] is False
    assert diag["client_id_present"] is True
    assert diag["client_secret_present"] is False
    assert "VERCEL_OAUTH_CLIENT_SECRET" in diag["reason"]
    assert "cid" not in diag["reason"]
