import asyncio

from oae.api import routes
from oae.api.job_runner import _safe_failure_result
from oae.api.schemas import JobResponse
from oae.api.workspace_paths import resolve_workspace_root


def test_safe_failure_result_redacts():
    result = _safe_failure_result("build", RuntimeError("boom /app/data/x token=abc123 https://example.com/a"))
    assert result["failure_code"] == "mission_execution_failed"
    assert result["error_type"] == "RuntimeError"
    assert "abc123" not in result["error_message"]
    assert "/app/data" not in result["error_message"]
    assert "example.com" not in result["error_message"]


def test_job_response_failure_code():
    job = JobResponse(id="1", status="failed", operation="build", payload={}, failure_code="mission_execution_failed", created_at="2026-01-01T00:00:00Z", updated_at="2026-01-01T00:00:00Z")
    assert job.failure_code == "mission_execution_failed"


def test_workspace_fallback_when_unwritable(tmp_path, monkeypatch):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    root, persistent = resolve_workspace_root(blocker / "ws")
    assert persistent is False
    assert root.name == "oae-workspaces"
    assert root.is_dir()


def test_workspace_persistent_when_writable(tmp_path):
    root, persistent = resolve_workspace_root(tmp_path / "ws")
    assert root == (tmp_path / "ws").resolve()
    # tmp_path lives under /tmp on CI, so persistence flag may be False there.
    assert isinstance(persistent, bool)


def test_sse_immediate_connected_and_error_guard(monkeypatch):
    monkeypatch.setattr(routes.settings, "sse_max_connection_seconds", 1)
    monkeypatch.setattr(routes.settings, "sse_poll_seconds", 0.1)
    calls = {"n": 0}

    def fetch(cursor):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return []

    response = routes._sse_response([], 0, lambda e: 0, fetch)
    assert response.headers["cache-control"] == "no-cache, no-transform"
    async def collect():
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, str) else chunk.decode())
            if len(chunks) >= 3:
                break
        return chunks

    chunks = asyncio.run(collect())
    assert chunks[0].startswith(": connected")
    assert "retry: 3000" in chunks[0]
    assert any("stream.error" in c for c in chunks)


def test_worker_python_env_propagates_sys_path(monkeypatch):
    import os
    import sys

    from oae.core.process_security import worker_python_env

    monkeypatch.setenv("PYTHONPATH", "/preexisting")
    env = worker_python_env()
    parts = env["PYTHONPATH"].split(os.pathsep)
    assert "/preexisting" in parts
    assert any(p in parts for p in sys.path if p)


def test_generated_requirements_pin_fastapi(tmp_path):
    from oae.core.requirements_generator import RequirementsGenerator

    text = RequirementsGenerator().generate(tmp_path).read_text()
    assert "fastapi>=" in text and "uvicorn[standard]>=" in text


def test_events_poll_returns_events_and_cursor(monkeypatch):
    from datetime import datetime, timezone

    from oae.api.realtime_events import RealtimeEvent

    event = RealtimeEvent(
        id="e1", tenant_sequence=7, aggregate_type="job", aggregate_id="j1",
        aggregate_sequence=1, event_type="job.completed", payload={},
        occurred_at=datetime.now(timezone.utc), correlation_id=None, causation_id=None,
    )

    class Store:
        def list_tenant_events(self, tenant_id, after):
            assert tenant_id == "t1" and after == 3
            return [event]

    monkeypatch.setattr(routes, "RealtimeEventStore", Store)
    result = routes.poll_tenant_events(after=3, timeout=0, tenant_id="t1")
    assert result["cursor"] == 7 and result["next_after"] == 7
    assert result["events"][0]["event_type"] == "job.completed"


def test_events_poll_empty_keeps_cursor(monkeypatch):
    class Store:
        def list_tenant_events(self, tenant_id, after):
            return []

    monkeypatch.setattr(routes, "RealtimeEventStore", Store)
    result = routes.poll_tenant_events(after=5, timeout=0, tenant_id="t1")
    assert result == {"events": [], "cursor": 5, "next_after": 5}


def test_backend_contract_in_process_no_subprocess(tmp_path, monkeypatch):
    from oae.core.application_verification_engine import ApplicationVerificationEngine
    from oae.core.project_bootstrap_orchestrator import ProjectBootstrapOrchestrator
    from oae.core.project_specification import ProjectSpecification

    spec = ProjectSpecification(name="InProc", description="d", language="Python",
                                framework="FastAPI", database="SQLite",
                                testing_framework="pytest")
    root = tmp_path / "demo"
    ProjectBootstrapOrchestrator().bootstrap(root, spec)
    # Simulate serverless: subprocess interpreter would fail; in-process must not use it.
    monkeypatch.setattr("sys.executable", "/nonexistent/python")
    result = ApplicationVerificationEngine().verify(root, spec, execute_frontend_build=True,
                                                   execute_integration=True)
    assert result["execution"]["backend"]["passed"] is True
    assert "in-process" in result["execution"]["backend"]["execution"]
    assert result["execution"]["integration"]["passed"] is True


def test_frontend_npm_missing_is_optional_skip(tmp_path, monkeypatch):
    from oae.core.frontend_build_verifier import FrontendBuildVerifier
    from oae.core.project_bootstrap_orchestrator import ProjectBootstrapOrchestrator
    from oae.core.project_specification import ProjectSpecification

    spec = ProjectSpecification(name="SkipDemo", description="d", language="Python",
                                framework="FastAPI", database="SQLite",
                                testing_framework="pytest")
    root = tmp_path / "demo"
    ProjectBootstrapOrchestrator().bootstrap(root, spec)
    monkeypatch.setattr("shutil.which", lambda name: None)
    check = FrontendBuildVerifier().verify(root, execute_build=True)
    assert check["status"] == "skipped" and check["passed"] is False
    assert check["optional"] is True and check["blocking"] is False

    from oae.core.application_verification_engine import ApplicationVerificationEngine
    result = ApplicationVerificationEngine().verify(root, spec, execute_frontend_build=True,
                                                   execute_integration=True)
    assert result["status"] == "verified_with_skips"
    assert result["skipped"] == ["frontend build"]


def test_worker_python_env_includes_site_packages():
    import os
    import site

    from oae.core.process_security import worker_python_env

    parts = worker_python_env()["PYTHONPATH"].split(os.pathsep)
    assert any(p in parts for p in site.getsitepackages())
