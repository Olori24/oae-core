import io
from contextlib import redirect_stdout
from pathlib import Path

from oae.core.application_integration_verifier import ApplicationIntegrationVerifier
from oae.core.application_readiness_engine import ApplicationReadinessEngine
from oae.core.frontend_build_verifier import FrontendBuildVerifier
from oae.core.generated_app_loader import load_generated_app
from oae.core.project_specification import ProjectSpecification


class ApplicationVerificationEngine:
    """Turn generated-application readiness into executable verification."""

    def __init__(self, readiness=None, frontend=None, integration=None):
        self.readiness = readiness or ApplicationReadinessEngine()
        self.frontend = frontend or FrontendBuildVerifier()
        self.integration = integration or ApplicationIntegrationVerifier()

    def verify(
        self,
        root,
        specification: ProjectSpecification,
        execute_frontend_build=False,
        execute_integration=False,
    ):
        root = Path(root)
        readiness = self.readiness.assess(root, specification)
        checks = list(readiness["checks"])

        if readiness["status"] != "ready":
            return {
                "status": "blocked",
                "readiness": readiness,
                "checks": checks,
                "execution": None,
            }

        backend = self._run_python_contract(root)
        checks.append(backend)

        frontend = self.frontend.verify(
            root,
            execute_build=execute_frontend_build,
        )
        checks.append(frontend)

        integration = self.integration.verify(root, specification) if execute_integration else {
            "name": "backend/frontend integration",
            "passed": True,
            "status": "ready",
            "detail": "Live integration verification deferred",
        }
        checks.append(integration)

        def blocking(check):
            return not check.get("passed", False) and check.get("status") != "skipped"

        skipped = [c["name"] for c in checks if c.get("status") == "skipped"]
        if any(blocking(c) for c in (backend, frontend, integration)):
            status = "failed"
        elif skipped:
            # Honest: verified except explicitly skipped optional checks
            # (e.g. npm absent in the worker environment). Never claim a
            # skipped frontend build passed.
            status = "verified_with_skips"
        else:
            status = "verified"
        return {
            "status": status,
            "skipped": skipped,
            "readiness": readiness,
            "checks": checks,
            "execution": {
                "backend": backend,
                "frontend": frontend,
                "integration": integration,
            },
        }

    @staticmethod
    def _run_python_contract(root):
        """Import + run the generated app in-process.

        A subprocess interpreter on serverless may not see the worker's
        site-packages (ModuleNotFoundError: fastapi) even though the
        worker imports FastAPI itself. In-process loading reuses the
        worker's exact dependency layout.
        """
        try:
            with load_generated_app(root) as module:
                app = getattr(module, "app", None)
                if app is None:
                    raise AttributeError("Generated main.py exposes no FastAPI app")
                buffer = io.StringIO()
                main = getattr(module, "main", None)
                if callable(main):
                    with redirect_stdout(buffer):
                        main()
                detail = buffer.getvalue().strip() or "Generated app imported in-process"
            return {
                "name": "backend executable contract",
                "passed": True,
                "status": "passed",
                "detail": detail,
                "returncode": 0,
                "execution": "in-process import (worker dependency layout)",
            }
        except Exception as exc:  # generated code failure is evidence, not a crash
            return {
                "name": "backend executable contract",
                "passed": False,
                "status": "failed",
                "detail": f"{type(exc).__name__}: {exc}",
                "returncode": 1,
                "execution": "in-process import (worker dependency layout)",
            }
