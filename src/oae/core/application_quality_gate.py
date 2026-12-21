from oae.core.application_verification_engine import ApplicationVerificationEngine
from oae.core.project_specification import ProjectSpecification


class ApplicationQualityGate:
    """Single production-candidate gate for generated applications."""

    def __init__(self, verifier=None):
        self.verifier = verifier or ApplicationVerificationEngine()

    def evaluate(self, root, specification: ProjectSpecification, execute_frontend_build=True):
        result = self.verifier.verify(
            root,
            specification,
            execute_frontend_build=execute_frontend_build,
        )
        blockers = [
            check["detail"]
            for check in result["checks"]
            if not check.get("passed", False) and check.get("status") != "skipped"
        ]
        skipped = [
            check["detail"]
            for check in result["checks"]
            if check.get("status") == "skipped"
        ]

        return {
            "status": "production_candidate"
            if result["status"] in {"verified", "verified_with_skips"}
            else "blocked",
            "verified": result["status"] in {"verified", "verified_with_skips"},
            "readiness_score": result["readiness"]["score"],
            "blockers": blockers,
            "skipped": skipped,
            "verification": result,
        }
