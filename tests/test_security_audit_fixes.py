"""Security audit fixes: LLM transport SSRF guard + AI route rate limits."""
import pytest
from fastapi.testclient import TestClient

from oae.api.app import app
from oae.core.llm_providers import (
    LLMUnavailable,
    _http_transport,
    _NoRedirectHandler,
    _validate_provider_url,
)


@pytest.mark.parametrize("url", [
    "http://api.example.com/v1/chat/completions",          # plain http, public
    "https://169.254.169.254/latest/meta-data/",           # cloud metadata
    "https://10.0.0.5/v1/chat/completions",                # RFC1918
    "https://192.168.1.10/v1/chat/completions",            # RFC1918
    "https://[fd00::1]/v1/chat/completions",               # IPv6 ULA
    "ftp://api.example.com/x",                             # wrong scheme
    "https://user:pass@api.example.com/v1",                # embedded creds
])
def test_provider_url_guard_blocks_ssrf_targets(url):
    with pytest.raises(LLMUnavailable):
        _validate_provider_url(url)


def test_provider_url_guard_allows_loopback_dev_and_transport_refuses_redirect():
    _validate_provider_url("http://localhost:11434/v1/chat/completions")
    handler = _NoRedirectHandler()
    assert handler.redirect_request(None, None, 307, "x", {}, "https://169.254.169.254/") is None
    with pytest.raises(LLMUnavailable):
        _http_transport("https://169.254.169.254/", {}, {}, 1.0)


def _client(tmp_path, monkeypatch):
    import oae.api.db as database
    from oae.api import llm_brain as brain

    monkeypatch.setattr(database.settings, "database_url", f"sqlite:///{tmp_path}/oae.db")
    brain._ENSURED.clear()
    for name in ("OAE_LLM_PROVIDER", "OAE_LLM_API_KEY", "AI_GATEWAY_API_KEY", "VERCEL_OIDC_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(brain, "TRANSPORT_OVERRIDE", None)
    return TestClient(app)


def test_ai_respond_rate_limited_per_tenant(tmp_path, monkeypatch):
    from oae.api import ai_routes

    monkeypatch.setattr(ai_routes.settings, "api_control_rate_limit_per_minute", 2)
    client = _client(tmp_path, monkeypatch)
    created = client.post("/v1/tenants", json={"name": "Rate Tenant"})
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    payload = {"messages": [{"role": "user", "content": "hello there friend"}]}
    assert client.post("/v1/ai/respond", headers=headers, json=payload).status_code == 200
    assert client.post("/v1/ai/respond", headers=headers, json=payload).status_code == 200
    limited = client.post("/v1/ai/respond", headers=headers, json=payload)
    assert limited.status_code == 429
    assert limited.headers.get("retry-after") == "60"


def test_brain_config_probe_rate_limited(tmp_path, monkeypatch):
    from oae.api import llm_brain as brain

    client = _client(tmp_path, monkeypatch)
    monkeypatch.setattr(brain, "validate_public_url", lambda url: url)
    monkeypatch.setattr(
        brain, "_probe_config", lambda tenant_id, config: (False, None, None)
    )
    created = client.post("/v1/tenants", json={"name": "Probe Tenant"})
    assert created.status_code == 201, created.text
    headers = {"Authorization": f"Bearer {created.json()['api_key']}"}
    body = {"provider": "openai", "api_key": "sk-test-probe-limit"}
    for _ in range(10):
        assert client.put("/v1/brain/config", headers=headers, json=body).status_code == 200
    assert client.put("/v1/brain/config", headers=headers, json=body).status_code == 429
