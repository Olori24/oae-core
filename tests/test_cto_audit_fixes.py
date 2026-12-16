"""Regression tests for the CTO audit fixes (branch cto/audit-fixes)."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from oae.api.app import app
from oae.api.auth import _verify_hash, hash_key
from oae.api.config import Settings
from oae.api.schemas import JobCreate
from oae.api.worker_routes import _authorized
from oae.core import ai_gateway
from oae.core.process_security import ProcessPolicyError, _validate_git_arguments


@pytest.mark.parametrize(
    "arguments",
    [
        ["clone", "--upload-pack=touch /tmp/pwn", "https://github.com/a/b.git"],
        ["clone", "--config=protocol.ext.allow=always", "https://github.com/a/b.git"],
        ["clone", "-cprotocol.ext.allow=always", "https://github.com/a/b.git"],
        ["fetch", "--git-dir=/etc", "origin"],
        ["clone", "ext::sh -c id"],
        ["push", "--receive-pack=id", "origin", "main"],
    ],
)
def test_git_option_value_forms_are_rejected(arguments):
    with pytest.raises(ProcessPolicyError):
        _validate_git_arguments(arguments)


def test_git_normal_arguments_still_allowed():
    assert _validate_git_arguments(["switch", "-c", "feature/x"]) == ["switch", "-c", "feature/x"]
    assert _validate_git_arguments(["commit", "-m", "feat:: thing"])[0] == "commit"
    assert _validate_git_arguments(["clone", "--depth", "1", "https://github.com/a/b.git"])


def test_worker_tick_secret_comparison():
    assert _authorized("Bearer s3cret", "s3cret")
    assert not _authorized("Bearer s3cre", "s3cret")
    assert not _authorized("Bearer s3cret", None)
    assert not _authorized(None, "s3cret")


def test_pbkdf2_stored_iterations_are_bounded():
    import base64 as _b64
    import hashlib as _hl

    raw = "oae_test-key"
    salt = b"0123456789abcdef"
    digest = _hl.pbkdf2_hmac("sha256", raw.encode(), salt, 310_000)
    stored = "$".join((
        "pbkdf2_sha256", "310000",
        _b64.urlsafe_b64encode(salt).decode().rstrip("="),
        _b64.urlsafe_b64encode(digest).decode().rstrip("="),
    ))
    assert _verify_hash(raw, stored)
    parts = stored.split("$")
    parts[1] = "999999999"
    assert not _verify_hash(raw, "$".join(parts))
    parts[1] = "0"
    assert not _verify_hash(raw, "$".join(parts))


def test_config_production_case_cannot_bypass_wildcard_checks():
    with pytest.raises(ValueError, match="wildcard"):
        Settings(app_env=" Production ", cors_origins=["*"], allowed_hosts=["example.com"])


def test_config_rejects_non_positive_limits():
    with pytest.raises(ValueError):
        Settings(durable_job_lease_seconds=0)
    with pytest.raises(ValueError):
        Settings(api_control_rate_limit_per_minute=-1)
    assert Settings(api_control_rate_limit_per_minute=0).api_control_rate_limit_per_minute == 0


def test_job_payload_is_bounded():
    JobCreate(operation="analyze", payload={"repository_url": "https://github.com/a/b"})
    with pytest.raises(ValueError):
        JobCreate(operation="analyze", payload={"blob": "x" * (70 * 1024)})


def test_cors_preflight_allows_delete():
    client = TestClient(app)
    response = client.options(
        "/v1/projects/some-id",
        headers={
            "Origin": "https://example.com",
            "Access-Control-Request-Method": "DELETE",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert response.status_code == 200
    assert "DELETE" in response.headers["access-control-allow-methods"]


def test_openapi_declares_bearer_security():
    spec = app.openapi()
    assert "HTTPBearer" in spec["components"]["securitySchemes"]
    assert spec["paths"]["/v1/me"]["get"]["security"]


def test_ai_gateway_rejects_malformed_choices(monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-key")

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return json.dumps({"choices": ["not-a-dict"]}).encode()

    monkeypatch.setattr(ai_gateway.request, "urlopen", lambda req, timeout: FakeResponse())
    with pytest.raises(ai_gateway.AIGatewayUnavailable):
        ai_gateway.generate_engineering_response(messages=[{"role": "user", "content": "hi"}])


def test_ai_gateway_rejects_oversized_response(monkeypatch):
    monkeypatch.setenv("AI_GATEWAY_API_KEY", "test-key")

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size=-1):
            return b"x" * (ai_gateway._MAX_GATEWAY_RESPONSE_BYTES + 1)

    monkeypatch.setattr(ai_gateway.request, "urlopen", lambda req, timeout: FakeResponse())
    with pytest.raises(ai_gateway.AIGatewayUnavailable, match="too large"):
        ai_gateway.generate_engineering_response(messages=[{"role": "user", "content": "hi"}])


def test_hash_roundtrip_uses_expected_shape():
    stored = hash_key("oae_abc")
    prefix, digest = stored.split("$")
    assert prefix == "hmac_sha256"
    assert len(digest) == 64
    assert _verify_hash("oae_abc", stored)
    assert not _verify_hash("oae_other", stored)
