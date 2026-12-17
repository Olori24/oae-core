"""Load an OAE-generated FastAPI app in-process for contract verification.

Serverless platforms (Enzonic) install dependencies where the worker
process can import them, but a bare ``sys.executable`` subprocess may
resolve a different interpreter/site-packages layout and fail with
``ModuleNotFoundError: fastapi`` even though the worker itself imports
FastAPI fine. Loading the generated module in-process reuses the
worker's exact ``sys.path``/site-packages, so the contract check proves
the generated code imports and serves under the same dependency layout
that runs the worker — no subprocess interpreter guessing.

Only OAE-generated workspaces (our own templates) are loaded this way;
arbitrary repository code is never imported.
"""

from __future__ import annotations

import importlib.util
import sys
import uuid
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def load_generated_app(root):
    """Yield the generated ``src/main.py`` module, restoring import state."""
    root = Path(root)
    src = root / "src"
    main = src / "main.py"
    if not main.is_file():
        raise FileNotFoundError(f"Missing generated entrypoint: {main}")

    module_name = f"oae_generated_app_{uuid.uuid4().hex}"
    spec = importlib.util.spec_from_file_location(module_name, main)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load generated entrypoint: {main}")
    module = importlib.util.module_from_spec(spec)

    # Generated code imports sibling packages (``from api.health import``).
    # Snapshot/restore sys.path and any ``api*`` modules so repeated loads
    # of different generated apps cannot pollute each other or the worker.
    saved_path = list(sys.path)
    saved_api = {k: v for k, v in sys.modules.items() if k == "api" or k.startswith("api.")}
    for key in saved_api:
        del sys.modules[key]
    sys.path.insert(0, str(src))
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
        yield module
    finally:
        sys.modules.pop(module_name, None)
        for key in [k for k in sys.modules if k == "api" or k.startswith("api.")]:
            del sys.modules[key]
        sys.modules.update(saved_api)
        sys.path[:] = saved_path
