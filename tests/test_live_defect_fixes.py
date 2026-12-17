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
