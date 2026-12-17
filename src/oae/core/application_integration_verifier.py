from pathlib import Path

from oae.core.generated_app_loader import load_generated_app
from oae.core.project_specification import ProjectSpecification


class ApplicationIntegrationVerifier:
    """Verify that a generated FastAPI backend serves its health contract.

    Uses an in-process ASGI test client instead of spawning uvicorn in a
    subprocess: on serverless the subprocess interpreter may not resolve
    the worker's site-packages (ModuleNotFoundError: fastapi/uvicorn),
    and loopback servers are unreliable in function sandboxes. The ASGI
    transport exercises the real generated app and routing stack under
    the worker's exact dependency layout.
    """

    def verify(self, root, specification: ProjectSpecification, timeout=30):
        root = Path(root)
        if specification.framework != "FastAPI":
            return self._blocked(
                f"Integration verifier requires FastAPI, got {specification.framework}"
            )
        if not (root / "src" / "main.py").is_file():
            return self._blocked("Missing src/main.py")
        if not (root / "src" / "api" / "health.py").is_file():
            return self._blocked("Missing generated health contract")

        try:
            from fastapi.testclient import TestClient

            with load_generated_app(root) as module:
                app = getattr(module, "app", None)
                if app is None:
                    raise AttributeError("Generated main.py exposes no FastAPI app")
                with TestClient(app, raise_server_exceptions=False) as client:
                    response = client.get("/health")
            passed = response.status_code == 200 and response.json().get("status") == "healthy"
            return {
                "name": "backend/frontend integration",
                "passed": passed,
                "status": "passed" if passed else "failed",
                "detail": response.text[:500],
                "execution": "in-process ASGI test client (worker dependency layout)",
            }
        except Exception as exc:  # generated code failure is evidence
            return {
                "name": "backend/frontend integration",
                "passed": False,
                "status": "failed",
                "detail": f"{type(exc).__name__}: {exc}",
                "execution": "in-process ASGI test client (worker dependency layout)",
            }

    @staticmethod
    def _blocked(detail):
        return {
            "name": "backend/frontend integration",
            "passed": False,
            "status": "blocked",
            "detail": detail,
        }
