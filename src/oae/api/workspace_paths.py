import tempfile
from pathlib import Path

from oae.api.config import settings


def _probe(root: Path) -> bool:
    try:
        root.mkdir(parents=True, exist_ok=True)
        probe = root / ".oae-write-probe"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except OSError:
        return False


def resolve_workspace_root(configured: str | Path | None = None) -> tuple[Path, bool]:
    """Return (root, persistent). Falls back to /tmp when configured root is unwritable."""
    root = Path(configured or settings.workspace_root).expanduser().resolve()
    tmp_root = Path(tempfile.gettempdir()).resolve()
    if _probe(root):
        if configured is not None:
            return root, True
        persistent = tmp_root not in root.parents and root != tmp_root
        return root, persistent
    fallback = tmp_root / "oae-workspaces"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback, False


def allowed_workspace_roots() -> list[Path]:
    configured = Path(settings.workspace_root).expanduser().resolve()
    fallback = Path(tempfile.gettempdir()).resolve() / "oae-workspaces"
    return [configured, fallback] if configured != fallback else [configured]
