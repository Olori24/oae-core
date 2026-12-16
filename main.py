"""Repo-root FastAPI entrypoint for Enzonic Deploy's Python builder.

Enzonic's Python support is serverless-functions only and its builder
requires a literal ``app = FastAPI()`` in ``main.py`` (or ``app.py``) at
the repository root. This module satisfies that contract for both shapes:

- ``OAE_BACKGROUND_MODE=true`` — the dedicated ``oae-background`` project.
  Startup starts the durable worker and outbox relay threads via
  :mod:`oae.api.background`; only ``GET /health`` and ``GET /ready``
  (derived from ``background_state()``) are served. The full API is not
  mounted, so the background service exposes no tenant surface.
- Flag unset/false (default) — the existing API project. The full OAE API
  app is mounted unchanged and no background threads start, so picking up
  this entrypoint does not alter API behaviour. Governance/durable jobs
  still require the separate background project; do not enable the flag
  on the API project (functions scale to zero and would strand the loops).

The flag is read once at import time, matching how the builder imports
the module; changing it requires a redeploy/restart.
"""

import logging
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import JSONResponse

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

logger = logging.getLogger("oae.main")

BACKGROUND_MODE = os.getenv("OAE_BACKGROUND_MODE", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    if not BACKGROUND_MODE:
        yield
        return
    from oae.api import background

    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    stop, threads = background.start_background_threads(
        poll_seconds=float(os.getenv("OAE_BACKGROUND_POLL_SECONDS", "1.0")),
    )
    logger.info("oae_background_mode_started threads=%s", [t.name for t in threads])
    try:
        yield
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=10)
        logger.info("oae_background_mode_stopped")


app = FastAPI(
    title="Open Autonomous Engineer",
    version="0.6.0",
    lifespan=lifespan,
    # Probes only in background mode; in API mode the mounted app serves
    # its own docs/OpenAPI, so the outer app must not shadow them.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

if BACKGROUND_MODE:
    from oae.api import background

    def _probe(ready: bool) -> JSONResponse:
        state = background.background_state()
        loops_alive = bool(state["worker_alive"] and state["relay_alive"])
        ok = loops_alive
        return JSONResponse(
            status_code=200 if ok else 503,
            content={
                "status": "ok" if ok else ("unavailable" if ready else "degraded"),
                "service": "oae-background",
                "worker": state["worker_alive"],
                "relay": state["relay_alive"],
            },
        )

    @app.get("/health", tags=["system"])
    def health() -> JSONResponse:
        return _probe(ready=False)

    @app.get("/ready", tags=["system"])
    def ready() -> JSONResponse:
        return _probe(ready=True)

    @app.get("/", tags=["system"])
    def root() -> JSONResponse:
        return _probe(ready=False)

else:
    from oae.api.app import app as _api_app

    app.mount("/", _api_app)

__all__ = ["BACKGROUND_MODE", "app"]
