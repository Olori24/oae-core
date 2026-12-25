import hashlib
import json
import logging
import os
import re
from pathlib import Path
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from oae.api.ai_routes import router as ai_router
from oae.api.config import settings
from oae.api.continuity_routes import router as continuity_router
from oae.api.conversation_routes import router as conversation_router
from oae.api.directory import router as directory_router
from oae.api.engineering_routes import router as engineering_router
from oae.api.history_routes import router as history_router
from oae.api.identity_data import router as identity_data_router
from oae.api.llm_brain import router as brain_router
from oae.api.mcp_http import router as mcp_router
from oae.api.oauth import router as oauth_router
from oae.api.observability import configure_error_tracking
from oae.api.platform_admin import router as platform_admin_router
from oae.api.product_routes import router as product_router
from oae.api.prompt_missions import router as prompt_mission_router
from oae.api.routes import router
from oae.api.skills import router as skills_router
from oae.api.tool_connections import router as tool_connection_router
from oae.api.worker_routes import router as worker_router


class JsonFormatter(logging.Formatter):
    """Emit compact JSON logs suitable for production aggregation."""

    def format(self, record):
        return json.dumps(
            {
                "timestamp": self.formatTime(record, self.datefmt),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
            }
        )


_handler = logging.StreamHandler()
_handler.setFormatter(JsonFormatter())
logging.getLogger("oae").handlers.clear()
logging.getLogger("oae").addHandler(_handler)
logging.getLogger("oae").setLevel(logging.INFO)
logger = logging.getLogger("oae.api")
configure_error_tracking(settings.sentry_dsn)


app = FastAPI(
    title="Open Autonomous Engineer API",
    version="0.6.0",
    description="Multi-tenant API for autonomous repository engineering.",
)

app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)
# Poll/mission payloads are repetitive JSON; gzip above 1 KiB cuts the
# truncation-prone transfer size without touching small responses.
app.add_middleware(GZipMiddleware, minimum_size=1024)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins,
    allow_credentials=False,
    # DELETE is a real API method (projects/memory/history); omitting it made
    # every cross-origin browser DELETE fail CORS preflight.
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization", "Content-Type", "X-Request-ID",
        # MCP Streamable HTTP client headers (browser-based clients).
        "MCP-Protocol-Version", "Mcp-Session-Id", "Last-Event-ID",
    ],
    expose_headers=["Mcp-Session-Id", "WWW-Authenticate", "Retry-After"],
)


def _request_id(request: Request) -> str:
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, str) and existing:
        return existing
    raw_request_id = request.headers.get("X-Request-ID", "")
    if 1 <= len(raw_request_id) <= 128 and all(32 <= ord(char) <= 126 for char in raw_request_id):
        request_id = raw_request_id
    else:
        request_id = str(uuid4())
    request.state.request_id = request_id
    return request_id


@app.middleware("http")
async def security_headers(request: Request, call_next):
    request_id = _request_id(request)
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    # Isolate the workspace origin: no cross-origin opener/resource sharing.
    response.headers["Cross-Origin-Opener-Policy"] = "same-origin"
    response.headers["Cross-Origin-Resource-Policy"] = "same-origin"
    # microphone=(self): the composer's voice input (SpeechRecognition)
    # needs mic access on our own origin; microphone=() silently killed it.
    response.headers["Permissions-Policy"] = "camera=(), microphone=(self), geolocation=(), payment=(), usb=()"
    if request.url.path.startswith(("/preview/", "/apps/")):
        # Prompt-mission previews are working apps from a fixed template with
        # fully escaped prompt/brief content; inline script is preview-scoped.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; connect-src 'self'; img-src data:; "
            "style-src 'unsafe-inline'; script-src 'unsafe-inline'"
        )
    elif request.url.path == "/admin":
        # Platform-admin page is a self-contained inline UI; data still
        # requires the verified-owner server gate on /v1/admin/*.
        response.headers["Content-Security-Policy"] = (
            "default-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; connect-src 'self'; img-src data:; "
            "style-src 'unsafe-inline'; script-src 'unsafe-inline'"
        )
        response.headers["Cache-Control"] = "no-store"
    elif request.url.path == "/oauth/authorize":
        # Consent handler sets its own CSP: form-action must include the
        # registered client's redirect origin or browsers silently block
        # the POST 302 back to Claude/ChatGPT. Only fill in if absent.
        if "content-security-policy" not in response.headers:
            response.headers["Content-Security-Policy"] = (
                "default-src 'none'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; "
                "form-action 'self'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
            )
    elif request.url.path in {"/docs", "/redoc"}:
        # FastAPI's Swagger/ReDoc pages load their UI bundle from jsDelivr and include
        # a small inline bootstrap script. Keep this exception scoped to documentation.
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; "
            "form-action 'self'; connect-src 'self'; img-src 'self' data: https://fastapi.tiangolo.com; "
            "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
            "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net"
        )
    else:
        response.headers["Content-Security-Policy"] = "default-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'"
    if settings.app_env == "production":
        response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    # Route-set Cache-Control wins (hosted max-age, preview no-store,
    # manifest); only fill in when the handler set none. API paths
    # always no-store.
    if request.url.path.startswith(("/v1/", "/mcp", "/oauth/")):
        response.headers["Cache-Control"] = "no-store"
    elif "cache-control" not in response.headers:
        response.headers["Cache-Control"] = "no-cache"
    return response


def _service_unavailable(request: Request, detail: str) -> JSONResponse:
    request_id = _request_id(request)
    return JSONResponse(
        status_code=503,
        content={
            "error": "service_unavailable",
            "detail": detail,
            "request_id": request_id,
        },
        headers={"Cache-Control": "no-store", "X-Request-ID": request_id, "Retry-After": "5"},
    )


@app.exception_handler(RuntimeError)
async def runtime_error_handler(request: Request, exc: RuntimeError):
    error_type = type(exc).__name__
    logger.error("runtime_error", extra={"path": request.url.path, "error_type": error_type})
    message = str(exc)
    if "database" in message.lower() or "postgres" in message.lower():
        detail = "Database configuration is unavailable. Check the production database integration."
    else:
        detail = "The service could not complete this request."
    return _service_unavailable(request, detail)


@app.exception_handler(Exception)
async def unhandled_error_handler(request: Request, exc: Exception):
    # Catch-all: API clients must never receive Starlette's HTML 500
    # page (it broke JSON polling and hid the request id). HTTPException
    # keeps its own handler/status/detail; this only sees the rest.
    logger.exception(
        "unhandled_error",
        extra={"path": request.url.path, "error_type": type(exc).__name__},
    )
    return _service_unavailable(
        request, "The service could not complete this request. Please retry."
    )


app.include_router(router)
app.include_router(engineering_router)
app.include_router(conversation_router)
app.include_router(continuity_router)
app.include_router(history_router)
app.include_router(ai_router)
app.include_router(product_router)
app.include_router(prompt_mission_router)
app.include_router(worker_router)
app.include_router(mcp_router)
app.include_router(oauth_router)
app.include_router(tool_connection_router)
app.include_router(brain_router)
app.include_router(directory_router)
app.include_router(skills_router)
app.include_router(identity_data_router)
app.include_router(platform_admin_router)


def _frontend_index() -> Path:
    """Locate the bundled frontend across repo, Docker, and wheel installs.

    ``OAE_FRONTEND_DIR`` wins when set (the Docker image sets it to
    ``/app/frontend``). Otherwise fall back to the repository layout
    (``<root>/frontend`` next to ``src/``) and then the working directory,
    so a non-editable install never crashes at import time just because
    the frontend bundle is absent.
    """
    configured = os.getenv("OAE_FRONTEND_DIR", "").strip()
    candidates = []
    if configured:
        candidates.append(Path(configured) / "index.html")
    candidates.append(Path(__file__).resolve().parents[3] / "frontend" / "index.html")
    candidates.append(Path.cwd() / "frontend" / "index.html")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return candidates[0]


_FRONTEND = _frontend_index()
# The frontend bundle is not part of the installed Python package; mounting a
# missing directory raises at import time and takes the whole API down.
if _FRONTEND.parent.is_dir():
    app.mount("/assets", StaticFiles(directory=_FRONTEND.parent), name="frontend-assets")


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest_file():
    path = _FRONTEND.parent / "manifest.webmanifest"
    if not path.is_file():
        return JSONResponse(status_code=503, content={"detail": "Frontend bundle unavailable."})
    return FileResponse(path, media_type="application/manifest+json", headers={"Cache-Control": "public, max-age=3600"})


@app.get("/sw.js", include_in_schema=False)
def service_worker_file():
    path = _FRONTEND.parent / "sw.js"
    if not path.is_file():
        return JSONResponse(status_code=503, content={"detail": "Frontend bundle unavailable."})
    return FileResponse(path, media_type="application/javascript", headers={"Cache-Control": "no-cache", "Service-Worker-Allowed": "/"})


_LANDING_CACHE: dict = {}


def _landing_html() -> tuple[str, str]:
    """Versioned landing HTML, cached until index or any asset changes.

    Previously every GET / re-read index.html and re-hashed every CSS/JS
    asset (~350 KiB of disk reads) — pure latency on the first mobile
    paint. Cache keyed by (mtime_ns, size) of index + referenced assets.
    """
    raw = _FRONTEND.read_text(encoding="utf-8")
    refs = sorted(set(re.findall(r'(/assets/[A-Za-z0-9_./-]+\.(?:css|js))"', raw)))
    stamp = []
    for path in [_FRONTEND] + [_FRONTEND.parent / r.removeprefix("/assets/") for r in refs]:
        try:
            st = path.stat()
            stamp.append((str(path), st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append((str(path), 0, 0))
    key = tuple(stamp)
    cached = _LANDING_CACHE.get("entry")
    if cached and cached[0] == key:
        return cached[1], cached[2]
    def _versioned(match: re.Match) -> str:
        rel = match.group(1)
        asset = _FRONTEND.parent / rel.removeprefix("/assets/")
        try:
            digest = hashlib.sha256(asset.read_bytes()).hexdigest()[:12]
        except OSError:
            return rel
        return f"{rel}?v={digest}"
    html = re.sub(r'(/assets/[A-Za-z0-9_./-]+\.(?:css|js))"', lambda m: _versioned(m) + '"', raw)
    etag = '"' + hashlib.sha256(html.encode()).hexdigest()[:32] + '"'
    _LANDING_CACHE["entry"] = (key, html, etag)
    return html, etag


@app.get("/", include_in_schema=False)
def landing_page(request: Request):
    """Serve the OAE evidence-first workspace from the repository frontend bundle."""
    if not _FRONTEND.is_file():
        return HTMLResponse(
            "<h1>OAE frontend unavailable</h1><p>frontend/index.html is missing.</p>",
            status_code=503,
        )
    html, etag = _landing_html()
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return HTMLResponse(html, headers={"ETag": etag})


def main() -> None:
    """Console entry point for ``oae-api``.

    Binds ``0.0.0.0:$PORT`` (default 8000) so platforms that inject a
    port — Enzonic, Render, Fly, Cloud Run — work without a custom
    start command. ``HOST`` overrides the bind address.
    """
    import uvicorn

    uvicorn.run(
        "oae.api.app:app",
        host=os.getenv("HOST", "0.0.0.0"),
        port=int(os.getenv("PORT", "8000")),
    )


if __name__ == "__main__":
    main()
