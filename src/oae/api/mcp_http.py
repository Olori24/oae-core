"""MCP Streamable HTTP transport for OAE (``POST /mcp``).

This is the remote counterpart of the stdio server in ``oae.mcp.server``:
the same governed tool surface, the same JSON-RPC lifecycle
(``initialize`` / ``notifications/initialized`` / ``ping`` / ``tools/list``
/ ``tools/call``), served statelessly over HTTP so remote MCP clients can
reach it. Responses are single JSON objects (the Streamable HTTP spec
allows this instead of an SSE stream); ``GET /mcp`` therefore returns
405, as the spec permits when no server-initiated stream is offered, and
no ``Mcp-Session-Id`` is issued.

Authentication is ``Authorization: Bearer <credential>`` on every
request, validated by the same ``require_principal`` used by the REST
API: either an existing tenant/principal API key, or an OAuth 2.1 access
token issued by ``oae.api.oauth`` (authorization code + PKCE, dynamic
client registration, consent bound to a workspace API key). OAuth tokens
are additionally scope-capped per tool (``oae:read`` / ``oae:write`` /
``oae:approve``; see ``TOOL_SCOPES``). Tool calls dispatch in-process to
the same route handlers with that principal, so tenant isolation, role
checks (viewer/operator/approver), control-plane rate limits, and the
worker-authorization / self-approval rules are enforced identically --
there is no second, weaker code path, and no shell/filesystem/database
tool is added.

Discovery: ``GET /.well-known/oauth-protected-resource`` publishes RFC
9728 protected-resource metadata naming this origin as its authorization
server, 401 responses carry a ``WWW-Authenticate: Bearer
resource_metadata="..."`` challenge, and RFC 8414 metadata lives at
``GET /.well-known/oauth-authorization-server`` -- the full flow hosted
clients (Claude.ai custom connectors, the ChatGPT app's custom
connectors) need. Directory submission is a separate, later step; see
docs/MCP.md and docs/MCP_SUBMISSION.md.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError
from starlette.concurrency import run_in_threadpool

from oae.api import routes, tool_connections
from oae.api.auth import TenantPrincipal, require_principal
from oae.api.config import settings
from oae.api.rate_limits import RateLimitExceeded, rate_limiter
from oae.api.schemas import (
    JobCreate,
    RepositoryCreate,
    RevisionCreate,
    WorkerAuthorizationCreate,
    WorkerAuthorizationDecision,
)
from oae.mcp.client import OaeApiError
from oae.mcp.server import SUPPORTED_PROTOCOL_VERSIONS, McpServer

router = APIRouter(tags=["mcp"])

# OAuth scope vocabulary, mapped to principal roles (viewer -> oae:read,
# operator -> +oae:write, approver/owner -> +oae:approve). API keys carry
# their full role; OAuth tokens are capped to the granted scopes, checked
# per tool below on top of the role checks in the route handlers.
MCP_SCOPES = ("oae:read", "oae:write", "oae:approve")

TOOL_SCOPES = {
    "oae_health": "oae:read",
    "oae_whoami": "oae:read",
    "oae_list_repositories": "oae:read",
    "oae_register_repository": "oae:write",
    "oae_pin_repository_revision": "oae:write",
    "oae_analyze_repository": "oae:write",
    "oae_create_mission": "oae:write",
    "oae_list_missions": "oae:read",
    "oae_mission_status": "oae:read",
    "oae_mission_evidence": "oae:read",
    "oae_list_workspaces": "oae:read",
    "oae_request_authorization": "oae:write",
    "oae_authorization_status": "oae:read",
    "oae_approve_authorization": "oae:approve",
    "oae_revoke_authorization": "oae:approve",
    "oae_list_connected_tools": "oae:read",
    # A connected-tool call can execute writes (after its own approval
    # gate), so it requires write scope even for read-only tools.
    "oae_call_connected_tool": "oae:write",
}

# Tool payloads are already capped at 64 KiB in the tool layer; this caps
# the whole JSON-RPC envelope so unauthenticated bodies stay bounded too.
MAX_MCP_BODY_BYTES = 256 * 1024


def _public_base_url(request: Request) -> str:
    """Canonical origin for resource identifiers (never a spoofed Host)."""
    if settings.public_base_url:
        return settings.public_base_url
    return str(request.base_url).rstrip("/")


def _rpc_error(
    status_code: int,
    code: int,
    message: str,
    *,
    headers: dict[str, str] | None = None,
    request_id: Any = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}},
        headers=headers,
    )


def _jsonable(value: Any) -> Any:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    return value


class _InProcessOaeClient:
    """Governed tool client dispatching to the REST route handlers.

    Mirrors ``OaeApiClient`` (the stdio server's HTTP client) method for
    method, but calls the handlers directly with the already-authenticated
    principal instead of making a loopback HTTP request. Handler-raised
    ``HTTPException``/validation errors become ``OaeApiError`` with the
    same status/message shape the HTTP client produces, so tool errors
    read identically on both transports. The raw API key is never stored.
    """

    def __init__(self, principal: TenantPrincipal, background_tasks: BackgroundTasks) -> None:
        self._principal = principal
        self._background_tasks = background_tasks

    def _call(self, handler: Callable[[], Any]) -> Any:
        try:
            return _jsonable(handler())
        except HTTPException as exc:
            detail = exc.detail
            text = detail if isinstance(detail, str) else json.dumps(detail)[:500]
            raise OaeApiError(
                f"OAE API returned HTTP {exc.status_code}: {text}", status=exc.status_code
            ) from exc
        except ValidationError as exc:
            # loc/msg only: pydantic's full error echo includes input values.
            problems = "; ".join(
                f"{'.'.join(str(part) for part in err['loc'])}: {err['msg']}"
                for err in exc.errors()[:5]
            )
            raise OaeApiError(f"OAE API returned HTTP 422: {problems}", status=422) from exc

    def health(self) -> Any:
        return self._call(routes.health)

    def whoami(self) -> Any:
        return self._call(lambda: routes.me(tenant_id=self._principal.tenant_id))

    def list_repositories(self, *, limit: int, cursor: str | None) -> Any:
        return self._call(
            lambda: routes.list_repositories(
                response=Response(), limit=limit, after=cursor,
                tenant_id=self._principal.tenant_id,
            )
        )

    def register_repository(self, body: dict[str, Any]) -> Any:
        return self._call(
            lambda: routes.create_repository(
                RepositoryCreate.model_validate(body), principal=self._principal
            )
        )

    def pin_revision(self, repository_id: str, body: dict[str, Any]) -> Any:
        return self._call(
            lambda: routes.pin_repository_revision(
                repository_id, RevisionCreate.model_validate(body), principal=self._principal
            )
        )

    def create_job(self, body: dict[str, Any]) -> Any:
        # BackgroundTasks are collected and attached to the MCP response,
        # preserving the REST semantics: the mission is queued (202-style)
        # and any non-durable runner executes after the response is sent.
        return self._call(
            lambda: routes.create_job(
                JobCreate.model_validate(body), self._background_tasks, principal=self._principal
            )
        )

    def list_jobs(self, *, limit: int, cursor: str | None) -> Any:
        return self._call(
            lambda: routes.list_jobs(
                response=Response(), limit=limit, after=cursor,
                tenant_id=self._principal.tenant_id,
            )
        )

    def get_job(self, job_id: str) -> Any:
        return self._call(
            lambda: routes.get_job(job_id, tenant_id=self._principal.tenant_id)
        )

    def list_workspaces(
        self, *, limit: int, cursor: str | None, repository_id: str | None
    ) -> Any:
        return self._call(
            lambda: routes.list_workspaces(
                response=Response(), repository_id=repository_id, limit=limit, after=cursor,
                tenant_id=self._principal.tenant_id,
            )
        )

    def request_authorization(self, body: dict[str, Any]) -> Any:
        return self._call(
            lambda: routes.request_worker_authorization(
                WorkerAuthorizationCreate.model_validate(body), principal=self._principal
            )
        )

    def get_authorization(self, authorization_id: str) -> Any:
        return self._call(
            lambda: routes.get_worker_authorization(
                authorization_id, tenant_id=self._principal.tenant_id
            )
        )

    def approve_authorization(self, authorization_id: str, body: dict[str, Any]) -> Any:
        return self._call(
            lambda: routes.approve_worker_authorization(
                authorization_id,
                WorkerAuthorizationDecision.model_validate(body),
                principal=self._principal,
            )
        )

    def list_tool_connections(self) -> Any:
        return self._call(lambda: tool_connections.list_connections(principal=self._principal))

    def call_connected_tool(self, connection_id: str, tool_name: str, arguments: dict[str, Any]) -> Any:
        def run():
            result = tool_connections.call_tool(
                connection_id, tool_name,
                tool_connections.ToolCallCreate(arguments=arguments),
                principal=self._principal,
            )
            if hasattr(result, "body"):
                return json.loads(result.body)
            return result
        return self._call(run)

    def list_skills(self, query: str) -> Any:
        from oae.api import skills as skills_mod
        return self._call(lambda: skills_mod.list_skills(q=query, limit=50, principal=self._principal))

    def install_skill(self, slug: str) -> Any:
        from oae.api import skills as skills_mod
        return self._call(lambda: skills_mod.install(slug, principal=self._principal))

    def recommend_skills(self, prompt: str) -> Any:
        from oae.api import skills as skills_mod
        return self._call(lambda: skills_mod.recommend(
            skills_mod.RecommendRequest(prompt=prompt, auto_install=True),
            principal=self._principal))

    def revoke_authorization(self, authorization_id: str) -> Any:
        return self._call(
            lambda: routes.revoke_worker_authorization(
                authorization_id, principal=self._principal
            )
        )


def _handle_sync(
    *, authorization: str | None, resource_metadata_url: str, raw_body: bytes
) -> Response:
    """Authenticate, rate-limit, and dispatch one JSON-RPC message.

    Runs in a threadpool: principal lookup and tool handlers are blocking
    database work, and ``oae_mission_status`` may wait (bounded) inline.
    """
    try:
        principal = require_principal(authorization)
    except HTTPException:
        challenge = f'Bearer resource_metadata="{resource_metadata_url}"'
        if authorization:
            challenge += ', error="invalid_token"'
        return _rpc_error(
            401, -32001, "Bearer tenant API key required",
            headers={"WWW-Authenticate": challenge},
        )
    try:
        rate_limiter.enforce(
            scope="mcp-http",
            subject=principal.tenant_id,
            limit=settings.api_control_rate_limit_per_minute,
        )
    except RateLimitExceeded as exc:
        return _rpc_error(429, -32002, str(exc), headers={"Retry-After": "60"})

    try:
        message = json.loads(raw_body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _rpc_error(400, -32700, "Parse error")
    if isinstance(message, list):
        # JSON-RPC batching was removed from MCP in 2025-06-18.
        return _rpc_error(400, -32600, "Invalid Request: batching is not supported")
    if not isinstance(message, dict):
        return _rpc_error(400, -32600, "Invalid Request")

    if principal.scopes is not None:
        # OAuth token: scope-cap on top of role checks. Unknown tools fall
        # through to the tool layer's own error; known tools need their
        # scope, everything else (initialize/tools/list/ping) needs read.
        required = "oae:read"
        if message.get("method") == "tools/call":
            params = message.get("params")
            tool_name = params.get("name") if isinstance(params, dict) else None
            required = TOOL_SCOPES.get(tool_name, "oae:read") if isinstance(tool_name, str) else "oae:read"
        if required not in principal.scopes:
            challenge = (
                f'Bearer resource_metadata="{resource_metadata_url}", '
                f'error="insufficient_scope", scope="{required}"'
            )
            return _rpc_error(
                403, -32003, f"Insufficient scope: {required} required",
                headers={"WWW-Authenticate": challenge},
                request_id=message.get("id"),
            )

    background_tasks = BackgroundTasks()
    server = McpServer(_InProcessOaeClient(principal, background_tasks))
    response = server.handle(message)
    if response is None:
        # Notification (e.g. notifications/initialized): 202, no body.
        return Response(status_code=202, background=background_tasks)
    return JSONResponse(content=response, background=background_tasks)


@router.post("/mcp", summary="MCP Streamable HTTP endpoint (JSON-RPC 2.0)")
async def mcp_endpoint(request: Request) -> Response:
    """Stateless Streamable HTTP MCP: one JSON-RPC message per POST.

    Requires ``Authorization: Bearer <tenant API key>``. Notifications
    return 202 with no body; requests return a single JSON-RPC response.
    """
    origin = request.headers.get("origin")
    if origin and settings.mcp_allowed_origins and origin not in settings.mcp_allowed_origins:
        return _rpc_error(403, -32003, "Origin not allowed")
    content_type = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if content_type != "application/json":
        return _rpc_error(415, -32600, "Content-Type must be application/json")
    accept = request.headers.get("accept", "")
    if accept and not any(
        token in accept
        for token in ("application/json", "text/event-stream", "application/*", "*/*")
    ):
        return _rpc_error(406, -32600, "Accept must include application/json")
    protocol_version = request.headers.get("mcp-protocol-version")
    if protocol_version and protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
        return _rpc_error(
            400, -32600, f"Unsupported MCP-Protocol-Version: {protocol_version}"
        )
    raw_body = await request.body()
    if len(raw_body) > MAX_MCP_BODY_BYTES:
        return _rpc_error(413, -32600, "Request body too large")
    resource_metadata_url = f"{_public_base_url(request)}/.well-known/oauth-protected-resource"
    return await run_in_threadpool(
        _handle_sync,
        authorization=request.headers.get("authorization"),
        resource_metadata_url=resource_metadata_url,
        raw_body=raw_body,
    )


@router.api_route("/mcp", methods=["GET", "DELETE"], include_in_schema=False)
def mcp_stream_not_offered() -> JSONResponse:
    """No server-initiated SSE stream and no sessions to terminate."""
    return _rpc_error(
        405, -32600, "Method not allowed: POST JSON-RPC messages to /mcp",
        headers={"Allow": "POST"},
    )


@router.get(
    "/.well-known/oauth-protected-resource",
    summary="OAuth protected-resource metadata (RFC 9728)",
)
@router.get(
    "/.well-known/oauth-protected-resource/mcp",
    include_in_schema=False,
)
def oauth_protected_resource(request: Request) -> JSONResponse:
    """Discovery metadata for the MCP resource (RFC 9728).

    This origin is its own authorization server (``oae.api.oauth``), so
    hosted MCP clients can run the full OAuth flow against it.
    """
    base = _public_base_url(request)
    return JSONResponse(
        content={
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": list(MCP_SCOPES),
            "resource_name": "OAE · Open Autonomous Engineer (MCP)",
            "resource_documentation": f"{base}/documentation",
            "resource_policy_uri": f"{base}/privacy",
        }
    )
