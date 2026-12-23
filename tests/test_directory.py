from fastapi.testclient import TestClient

from oae.api.app import app
from oae.mcp.tools import TOOLS

c = TestClient(app)


def test_public_pages():
    for path, needle in [
        ("/privacy", "Privacy"),
        ("/terms", "Terms"),
        ("/support", "hello@nsos.top"),
        ("/documentation", "20 tools"),
    ]:
        r = c.get(path)
        assert r.status_code == 200 and needle in r.text
    r = c.get("/logo.svg")
    assert r.status_code == 200 and "svg" in r.headers["content-type"]


def test_challenge_unconfigured_404(monkeypatch):
    monkeypatch.delenv("OPENAI_APPS_CHALLENGE_TOKEN", raising=False)
    assert c.get("/.well-known/openai-apps-challenge").status_code == 404
    monkeypatch.setenv("OPENAI_APPS_CHALLENGE_TOKEN", "tok123")
    r = c.get("/.well-known/openai-apps-challenge")
    assert r.text == "tok123"


def test_clients_requires_auth():
    assert c.get("/v1/oauth/clients").status_code == 401
    assert c.delete("/v1/oauth/clients/x").status_code == 401


def test_all_tools_directory_annotations():
    assert len(TOOLS) == 20
    for t in TOOLS:
        assert t["title"] and len(t["name"]) <= 64
        a = t["annotations"]
        assert {"readOnlyHint", "destructiveHint", "openWorldHint"} <= set(a)


def test_directory_discovery_and_homepage_links():
    for path in ["/robots.txt", "/.well-known/security.txt"]:
        r = c.get(path)
        assert r.status_code == 200 and "hello@nsos.top" in r.text or "Disallow: /mcp" in r.text
    r = c.get("/favicon.ico", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"] == "/logo.svg"
    home = c.get("/")
    for href in ["/privacy", "/terms", "/support", "/documentation"]:
        assert f'href="{href}"' in home.text
    # Support email stays readable in raw HTML (Cloudflare email_off).
    assert "<!--email_off-->" in c.get("/support").text
    assert "hello@nsos.top" in c.get("/privacy").text


def test_oauth_metadata_points_at_live_pages():
    r = c.get("/.well-known/oauth-protected-resource")
    assert r.status_code == 200
    body = r.json()
    assert body["resource_documentation"].endswith("/documentation")
    assert body["resource_policy_uri"].endswith("/privacy")
    r = c.get("/.well-known/oauth-authorization-server")
    assert r.json()["service_documentation"].endswith("/documentation")


def test_health_tool_description_is_honest_about_auth():
    health = next(t for t in TOOLS if t["name"] == "oae_health")
    assert "No API key required" not in health["description"]
