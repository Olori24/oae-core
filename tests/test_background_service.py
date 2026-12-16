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


def _stub_loops(monkeypatch):
    monkeypatch.setattr(background, "_require_configuration", lambda: None)
    monkeypatch.setattr(background, "_worker_loop", lambda stop, **_kw: None)
    monkeypatch.setattr(background, "_relay_loop", lambda stop, **_kw: None)


def test_start_background_threads_migrates_before_starting_loops(monkeypatch):
    _stub_loops(monkeypatch)
    monkeypatch.setattr(background.settings, "auto_migrate_enabled", True)
    calls = []
    monkeypatch.setattr(
        background,
        "ensure_postgres_migrations",
        lambda: calls.append("migrate") or ["0002_durable_job_worker_foundation.sql"],
    )
    stop, threads = background.start_background_threads(poll_seconds=0.01)
    stop.set()
    for thread in threads:
        thread.join(timeout=5)
    assert calls == ["migrate"]
    state = background.background_state()
    assert state["migrations_applied"] == ["0002_durable_job_worker_foundation.sql"]
    assert state["migration_error"] is None


def test_start_background_threads_fails_loud_when_migration_fails(monkeypatch):
    import pytest

    _stub_loops(monkeypatch)
    monkeypatch.setattr(background.settings, "auto_migrate_enabled", True)

    def fail():
        raise RuntimeError("relation workers does not exist")

    monkeypatch.setattr(background, "ensure_postgres_migrations", fail)
    with pytest.raises(RuntimeError, match="workers"):
        background.start_background_threads(poll_seconds=0.01)
    state = background.background_state()
    assert state["worker_alive"] is False
    assert state["relay_alive"] is False
    assert state["migration_error"] == "RuntimeError"


def test_start_background_threads_honours_auto_migrate_opt_out(monkeypatch):
    _stub_loops(monkeypatch)
    monkeypatch.setattr(background.settings, "auto_migrate_enabled", False)

    def forbidden():
        raise AssertionError("migrations must not run when opted out")

    monkeypatch.setattr(background, "ensure_postgres_migrations", forbidden)
    stop, threads = background.start_background_threads(poll_seconds=0.01)
    stop.set()
    for thread in threads:
        thread.join(timeout=5)
    assert background.background_state()["migrations_applied"] == []
