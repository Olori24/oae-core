from pathlib import Path


class RequirementsGenerator:
    """
    Generates requirements.txt.
    """

    def generate(self, root):
        path = Path(root) / "requirements.txt"

        path.write_text(
            "fastapi>=0.141,<1\n"
            "uvicorn[standard]>=0.34,<1\n"
            "pytest>=9,<10\n"
        )

        return path
