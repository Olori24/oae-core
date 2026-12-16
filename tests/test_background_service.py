"""Combined durable worker + relay background service (Enzonic server mode)."""

import threading
import time

import oae.api.background as background
from oae.api.config import Settings


def test_worker_only_service_detects_postgres_backend(monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("ALLOWED_HOSTS", '["oae.nsos.top"]')
    monkeypatch.setenv("CORS_ORIGINS", '["https://oae.nsos.top"]')
    monkeypatch.setenv("DURABLE_JOBS_ENABLED", "true")
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "OAE_WORKER_DATABASE_URL", "postgresql://oae_worker:secret@db.example/oae"
    )
    settings = Settings(_env_file=None)
    assert settings.resolved_database_url == ""
    assert settings.database_backend == "postgres"


def test_background_loops_survive_transient_errors(monkeypatch):
    calls = {"worker": 0, "relay": 0}
    stop = threading.Event()

    class FlakyRepository:
        def register_worker(self, **_kwargs):
            calls["worker"] += 1
            if calls["worker"] == 1:
                raise RuntimeError("db blip")
            return "worker-1"

        def recover_expired_leases(self):
            return 0

    class FakeWorker:
        def __init__(self, _repo, _worker_id):
            pass

        def run_once(self):
            stop.set()
            return True

    class FlakyRelay:
        def run_once(self, _batch):
            calls["relay"] += 1
            if calls["relay"] == 1:
                raise RuntimeError("db blip")
            return type("R", (), {"claimed": 0})()

    monkeypatch.setattr(background, "DurableJobRepository", FlakyRepository)
    monkeypatch.setattr(background, "DurableWorker", FakeWorker)
    monkeypatch.setattr(background, "OutboxRelay", FlakyRelay)

    worker_thread = threading.Thread(
        target=background._worker_loop,
        args=(stop,),
        kwargs={"name": "w", "pool": "engineering", "poll_seconds": 0.01},
    )
    worker_thread.start()
    worker_thread.join(timeout=5)
    assert not worker_thread.is_alive()
    assert calls["worker"] == 2  # retried after the transient failure

    relay_stop = threading.Event()
    relay_thread = threading.Thread(
        target=background._relay_loop,
        args=(relay_stop,),
        kwargs={"poll_seconds": 0.01, "batch_size": 10},
    )
    relay_thread.start()
    deadline = time.time() + 5
    while calls["relay"] < 2 and time.time() < deadline:
        time.sleep(0.01)
    relay_stop.set()
    relay_thread.join(timeout=5)
    assert calls["relay"] >= 2
    assert background.background_state()["relay_alive"] is False  # stopped cleanly
