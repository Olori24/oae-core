from fastapi.testclient import TestClient

from oae.api.app import app
from oae.mcp.tools import TOOLS

c = TestClient(app)


def test_public_pages():
    for path, needle in [
        ("/privacy", "Privacy"),
        ("/terms", "Terms"),
        ("/support", "hello@nsos.top"),
        ("/documentation", "17 tools"),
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
    assert len(TOOLS) == 17
    for t in TOOLS:
        assert t["title"] and len(t["name"]) <= 64
        a = t["annotations"]
        assert {"readOnlyHint", "destructiveHint", "openWorldHint"} <= set(a)
