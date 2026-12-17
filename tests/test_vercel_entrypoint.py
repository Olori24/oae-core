from fastapi.testclient import TestClient

from index import app


def test_vercel_entrypoint_serves_openapi_and_continuity_routes():
    client = TestClient(app)

    response = client.get("/openapi.json")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    paths = response.json()["paths"]
    assert "/v1/projects" in paths
    assert "/v1/runs/{run_id}/resume" in paths
    assert "/v1/runs/{run_id}/checkpoints" in paths


def test_vercel_entrypoint_routes_api_requests_to_fastapi():
    response = TestClient(app).get("/v1/projects")

    # The request must reach FastAPI's authenticated API, not a static HTML fallback.
    assert response.status_code in {401, 403}
    assert "text/html" not in response.headers.get("content-type", "")


def test_preview_database_override_is_scoped_to_preview_environment(monkeypatch):
    from oae.api.config import settings

    monkeypatch.setenv("VERCEL_ENV", "preview")
    monkeypatch.setenv("OAE_PREVIEW_DATABASE_URL", "postgresql://preview.example/oae")
    assert settings.resolved_database_url == "postgresql://preview.example/oae"
    assert settings.database_backend == "postgres"

    monkeypatch.setenv("VERCEL_ENV", "production")
    assert settings.resolved_database_url != "postgresql://preview.example/oae"


def test_httpx_is_runtime_dependency_for_vercel():
    # tool_connections imports httpx at module load; Vercel installs
    # runtime deps only, so httpx must not be dev-only.
    import tomllib
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    deps = tomllib.loads((root / "pyproject.toml").read_text())["project"]["dependencies"]
    assert any(d.startswith("httpx") for d in deps)
    assert "httpx" in (root / "requirements.txt").read_text()
