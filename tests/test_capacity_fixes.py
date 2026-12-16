"""Capacity fixes: HMAC API keys, health/ready split, rate-limiter cleanup."""

import base64
import hashlib

from fastapi.testclient import TestClient

import oae.api.auth as auth
import oae.api.db as database
from oae.api.app import app
from oae.api.config import Settings
from oae.api.rate_limits import DatabaseRateLimiter


def _use_sqlite(tmp_path, monkeypatch):
    url = f"sqlite:///{tmp_path / 'oae.db'}"
    monkeypatch.setattr(database.settings, "database_url", url)
    monkeypatch.setattr(auth.settings, "database_url", url)


def _pbkdf2_hash(raw: str) -> str:
    salt = b"0123456789abcdef"
    digest = hashlib.pbkdf2_hmac("sha256", raw.encode(), salt, 310_000)
    return "$".join(
        (
            "pbkdf2_sha256",
            "310000",
            base64.urlsafe_b64encode(salt).decode().rstrip("="),
            base64.urlsafe_b64encode(digest).decode().rstrip("="),
        )
    )


def test_legacy_pbkdf2_key_is_transparently_rehashed(tmp_path, monkeypatch):
    _use_sqlite(tmp_path, monkeypatch)
    client = TestClient(app)
    created = client.post("/v1/tenants", json={"name": "Legacy"})
    assert created.status_code == 201
    key = created.json()["api_key"]
    # Simulate a pre-fix key row.
    with database.db() as conn:
        conn.execute("UPDATE api_keys SET key_hash=?", (_pbkdf2_hash(key),))
    headers = {"Authorization": f"Bearer {key}"}
    assert client.get("/v1/me", headers=headers).status_code == 200
    with database.db() as conn:
        stored = conn.execute("SELECT key_hash FROM api_keys").fetchone()[0]
    assert stored.startswith("hmac_sha256$")
    # Still authenticates after migration, and bad keys are rejected.
    assert client.get("/v1/me", headers=headers).status_code == 200
    bad = {"Authorization": "Bearer oae_not-a-real-key"}
    assert client.get("/v1/me", headers=bad).status_code == 401


def test_health_is_liveness_and_ready_checks_db(tmp_path, monkeypatch):
    _use_sqlite(tmp_path, monkeypatch)
    client = TestClient(app)
    assert client.get("/health").json()["status"] == "ok"
    assert client.get("/ready").json()["status"] == "ok"


def test_rate_limiter_cleanup_is_periodic_not_per_call(tmp_path, monkeypatch):
    _use_sqlite(tmp_path, monkeypatch)
    limiter = DatabaseRateLimiter()
    with database.db() as conn:
        conn.execute(
            "INSERT INTO rate_limit_buckets(scope,subject,window_start,hit_count)"
            " VALUES('old','x',1,1)"
        )
    # First call may clean up; force last-cleanup to now, then old row survives.
    import time

    limiter._last_cleanup = time.time()
    limiter.enforce(scope="s", subject="y", limit=10)
    with database.db() as conn:
        rows = conn.execute(
            "SELECT COUNT(*) FROM rate_limit_buckets WHERE scope='old'"
        ).fetchone()[0]
    assert rows == 1


def test_authenticated_rate_limit_default_is_600():
    assert Settings().api_control_rate_limit_per_minute == 600
