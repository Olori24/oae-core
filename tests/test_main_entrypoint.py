"""Repo-root main.py entrypoint (Enzonic Python builder contract)."""

import importlib.util
import sys
from pathlib import Path
import threading

import pytest
from fastapi.testclient import TestClient


def _load_main(monkeypatch, background_mode: str | None):
    if background_mode is None:
        monkeypatch.delenv("OAE_BACKGROUND_MODE", raising=False)
    else:
        monkeypatch.setenv("OAE_BACKGROUND_MODE", background_mode)
    # Load by path under a unique name: other suites import unrelated
    # ``main`` modules, and sys.path order is not stable across tests.
    spec = importlib.util.spec_from_file_location(
        "oae_root_main", Path(__file__).resolve().parent.parent / "main.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["oae_root_main"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _restore_main_module():
    yield
    sys.modules.pop("oae_root_main", None)


def test_background_mode_starts_threads_and_serves_probes(monkeypatch):
    from oae.api import background

    started = {}

    def fake_start(poll_seconds=1.0):
        stop = threading.Event()
        started["stop"] = stop
        started["poll_seconds"] = poll_seconds
        return stop, []

    monkeypatch.setattr(background, "start_background_threads", fake_start)
    monkeypatch.setattr(
        background,
        "background_state",
        lambda: {"worker_alive": True, "relay_alive": True},
    )
    main = _load_main(monkeypatch, "true")
    assert main.BACKGROUND_MODE is True

    with TestClient(main.app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json() == {
            "status": "ok",
            "service": "oae-background",
            "worker": True,
            "relay": True,
        }
        assert client.get("/ready").status_code == 200
        # No tenant API surface on the background service.
        assert client.get("/v1/projects").status_code == 404
    # Lifespan shutdown stops the loops.
    assert started["stop"].is_set()


def test_background_mode_probes_degrade_when_loops_down(monkeypatch):
    from oae.api import background

    monkeypatch.setattr(
        background,
        "start_background_threads",
        lambda poll_seconds=1.0: (threading.Event(), []),
    )
    monkeypatch.setattr(
        background,
        "background_state",
        lambda: {"worker_alive": True, "relay_alive": False},
    )
    main = _load_main(monkeypatch, "1")

    with TestClient(main.app) as client:
        health = client.get("/health")
        assert health.status_code == 503
        assert health.json()["status"] == "degraded"
        assert health.json()["relay"] is False
        ready = client.get("/ready")
        assert ready.status_code == 503
        assert ready.json()["status"] == "unavailable"


def test_default_mode_mounts_full_api_without_background_threads(monkeypatch):
    from oae.api import background

    def fail_start(poll_seconds=1.0):  # pragma: no cover - must not run
        raise AssertionError("background threads started without the flag")

    monkeypatch.setattr(background, "start_background_threads", fail_start)
    main = _load_main(monkeypatch, None)
    assert main.BACKGROUND_MODE is False

    with TestClient(main.app) as client:
        # Full API still served (authenticated route, not a probe-only app).
        assert client.get("/v1/projects").status_code in {401, 403}
        assert "/v1/projects" in client.get("/openapi.json").json()["paths"]


@pytest.mark.parametrize("value", ["true", "TRUE", " yes ", "on", "1"])
def test_background_flag_truthy_values(monkeypatch, value):
    from oae.api import background

    monkeypatch.setattr(
        background,
        "start_background_threads",
        lambda poll_seconds=1.0: (threading.Event(), []),
    )
    assert _load_main(monkeypatch, value).BACKGROUND_MODE is True


@pytest.mark.parametrize("value", ["", "false", "0", "no", "off"])
def test_background_flag_falsy_values(monkeypatch, value):
    assert _load_main(monkeypatch, value).BACKGROUND_MODE is False
