"""Governed MCP tool definitions and dispatch for OAE.

Every tool maps to exactly one existing, authenticated OAE API route. There
is deliberately no shell, filesystem, arbitrary-HTTP, tenant-creation, or
principal-key tool: an AI client gets the same bounded authority as the API
key it was configured with, and nothing more. ``build`` missions additionally
require an approved worker authorization, enforced both here (fail fast) and
again server-side by the API.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from typing import Any, Protocol

from oae.mcp.client import OaeApiError

_GITHUB_REPO_URL = re.compile(r"^https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$")
_GITHUB_EXTERNAL_ID = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA40 = re.compile(r"^[a-fA-F0-9]{40}$")
_SHA256 = re.compile(r"^[a-fA-F0-9]{64}$")
_BRANCH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")
_MAX_PAYLOAD_BYTES = 64 * 1024
_TERMINAL_STATUSES = frozenset({"completed", "failed", "succeeded", "cancelled", "canceled"})


class OaeToolClient(Protocol):
    """Client seam shared by the stdio HTTP client and the in-process
    Streamable HTTP adapter. Both must enforce identical governance:
    the HTTP client via the API, the in-process adapter by calling the
    same route handlers with the authenticated principal."""

    def health(self) -> Any: ...
    def whoami(self) -> Any: ...
    def list_repositories(self, *, limit: int, cursor: str | None) -> Any: ...
    def register_repository(self, body: dict[str, Any]) -> Any: ...
    def pin_revision(self, repository_id: str, body: dict[str, Any]) -> Any: ...
    def create_job(self, body: dict[str, Any]) -> Any: ...
    def list_jobs(self, *, limit: int, cursor: str | None) -> Any: ...
    def get_job(self, job_id: str) -> Any: ...
    def list_workspaces(
        self, *, limit: int, cursor: str | None, repository_id: str | None
    ) -> Any: ...
    def request_authorization(self, body: dict[str, Any]) -> Any: ...
    def get_authorization(self, authorization_id: str) -> Any: ...
    def approve_authorization(self, authorization_id: str, body: dict[str, Any]) -> Any: ...
    def revoke_authorization(self, authorization_id: str) -> Any: ...
    def list_tool_connections(self) -> Any: ...
    def call_connected_tool(self, connection_id: str, tool_name: str, arguments: dict[str, Any]) -> Any: ...
    def list_skills(self, query: str) -> Any: ...
    def install_skill(self, slug: str) -> Any: ...
    def recommend_skills(self, prompt: str) -> Any: ...


class ToolInputError(ValueError):
    """Invalid tool arguments; surfaced to the client as a tool error."""


def _schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _string(description: str, *, max_length: int = 500, pattern: str | None = None) -> dict[str, Any]:
    schema: dict[str, Any] = {"type": "string", "description": description, "maxLength": max_length}
    if pattern:
        schema["pattern"] = pattern
    return schema


_LIMIT = {"type": "integer", "minimum": 1, "maximum": 100, "default": 25,
          "description": "Maximum records to return (1-100)."}
_CURSOR = _string("Opaque pagination cursor from a previous list response.", max_length=512)
_IDEMPOTENCY = _string(
    "Caller-chosen idempotency key; reuse it when retrying the same mission so OAE "
    "does not queue a duplicate.", max_length=200)


def _annotations(
    *,
    read_only: bool,
    destructive: bool = False,
    idempotent: bool = False,
    open_world: bool = True,
) -> dict[str, Any]:
    # open_world=False only where the tool touches nothing outside this
    # tenant's own OAE records (health/identity/list/status reads).
    # Anything that can reach GitHub, a connected tool, or grant/run
    # consequential work stays open-world, and approval / connected-tool
    # calls are destructive: they can change state outside OAE.
    return {
        "readOnlyHint": read_only,
        "destructiveHint": destructive,
        "idempotentHint": idempotent,
        "openWorldHint": open_world,
    }


TOOLS: list[dict[str, Any]] = [
    {
        "name": "oae_health",
        "title": "OAE health",
        "description": "Check that the configured OAE API is reachable and its database is healthy. Requires a connected workspace (OAuth or API key), like every MCP tool.",
        "inputSchema": _schema({}),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_whoami",
        "title": "OAE tenant identity",
        "description": "Return the tenant identity bound to the configured API key. Use this first to confirm which tenant/principal the MCP server acts as.",
        "inputSchema": _schema({}),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_list_repositories",
        "title": "List registered repositories",
        "description": "List repositories registered for the authenticated tenant.",
        "inputSchema": _schema({"limit": _LIMIT, "cursor": _CURSOR}),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_register_repository",
        "title": "Register repository",
        "description": (
            "Register a GitHub repository for the tenant (operator/owner key required). "
            "Only an external credential reference may be supplied, never a raw token."
        ),
        "inputSchema": _schema(
            {
                "external_id": _string("GitHub owner/repository, e.g. psf/requests.", max_length=200,
                                       pattern=r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"),
                "default_branch": _string("Default branch name.", max_length=255),
                "credential_ref": _string(
                    "Optional external secret-manager reference (secret://, vault://, "
                    "aws-secretsmanager://, gcp-secret-manager://). Never a raw credential.",
                    max_length=500),
            },
            ["external_id"],
        ),
        "annotations": _annotations(read_only=False),
    },
    {
        "name": "oae_pin_repository_revision",
        "title": "Pin repository revision",
        "description": "Pin an immutable observed commit revision for a registered repository (operator/owner key required).",
        "inputSchema": _schema(
            {
                "repository_id": _string("Registered repository ID.", max_length=120),
                "commit_sha": _string("40-character commit SHA.", max_length=40, pattern=r"^[a-fA-F0-9]{40}$"),
                "tree_sha": _string("Optional 40-character tree SHA.", max_length=40, pattern=r"^[a-fA-F0-9]{40}$"),
                "branch_name": _string("Optional branch the revision was observed on.", max_length=255),
                "manifest_sha256": _string("Optional SHA-256 manifest digest.", max_length=64,
                                           pattern=r"^[a-fA-F0-9]{64}$"),
            },
            ["repository_id", "commit_sha"],
        ),
        "annotations": _annotations(read_only=False),
    },
    {
        "name": "oae_analyze_repository",
        "title": "Analyze repository",
        "description": (
            "Queue a read-only repository-analysis mission for a public GitHub repository and "
            "return its mission ID. Poll oae_mission_status, then read oae_mission_evidence. "
            "Requires an operator/owner key."
        ),
        "inputSchema": _schema(
            {
                "repository_url": _string("Public GitHub URL, e.g. https://github.com/psf/requests.",
                                          max_length=500),
                "idempotency_key": _IDEMPOTENCY,
            },
            ["repository_url"],
        ),
        "annotations": _annotations(read_only=False),
    },
    {
        "name": "oae_create_mission",
        "title": "Create mission",
        "description": (
            "Queue a governed engineering mission. Operations: analyze (payload.repository_url), "
            "review (payload.findings), verify (payload.success, payload.checks), or build. "
            "Build missions are consequential and REQUIRE authorization_id from an approved "
            "oae_request_authorization; the API rejects them otherwise. Requires an operator/owner key."
        ),
        "inputSchema": _schema(
            {
                "operation": {"type": "string", "enum": ["analyze", "review", "verify", "build"],
                              "description": "Mission operation."},
                "payload": {"type": "object", "description": "Operation payload (see tool description).",
                            "additionalProperties": True},
                "workspace_id": _string("Optional tenant workspace ID the mission acts on.", max_length=120),
                "authorization_id": _string(
                    "Approved worker-authorization ID. Required for build missions.", max_length=120),
                "idempotency_key": _IDEMPOTENCY,
                "priority": {"type": "integer", "minimum": 0, "maximum": 1000, "default": 100,
                             "description": "Queue priority (0-1000)."},
            },
            ["operation"],
        ),
        "annotations": _annotations(read_only=False),
    },
    {
        "name": "oae_list_missions",
        "title": "List missions",
        "description": "List recent missions (jobs) for the authenticated tenant, newest first.",
        "inputSchema": _schema({"limit": _LIMIT, "cursor": _CURSOR}),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_mission_status",
        "title": "Mission status",
        "description": (
            "Get one mission's status and result. Optionally wait (bounded) for a terminal "
            "state instead of polling in a loop."
        ),
        "inputSchema": _schema(
            {
                "mission_id": _string("Mission (job) ID.", max_length=120),
                "wait_seconds": {"type": "integer", "minimum": 0, "maximum": 60, "default": 0,
                                 "description": "Wait up to this many seconds for completion (0-60)."},
            },
            ["mission_id"],
        ),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_mission_evidence",
        "title": "Mission evidence",
        "description": (
            "Return the evidence envelope for a mission: status, summary, schema version, "
            "repository, and the recorded evidence object. Evidence is reported exactly as "
            "persisted; an unfinished mission returns evidence=null rather than a guess."
        ),
        "inputSchema": _schema(
            {"mission_id": _string("Mission (job) ID.", max_length=120)}, ["mission_id"]),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_list_workspaces",
        "title": "List workspaces",
        "description": "List tenant workspaces, optionally filtered by registered repository ID.",
        "inputSchema": _schema(
            {"limit": _LIMIT, "cursor": _CURSOR,
             "repository_id": _string("Optional registered repository ID filter.", max_length=120)}),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_request_authorization",
        "title": "Request build authorization",
        "description": (
            "Request governed authorization for build execution (operator/owner key required). "
            "The request stays pending until a DIFFERENT principal with an approver/owner key "
            "approves it; self-approval is rejected by the API."
        ),
        "inputSchema": _schema(
            {
                "scope": {"type": "object", "description": "String-to-string scope, e.g. {\"repository_id\": \"...\"}.",
                          "additionalProperties": {"type": "string"}, "maxProperties": 20},
                "expires_in_seconds": {"type": "integer", "minimum": 60, "maximum": 604800, "default": 3600,
                                       "description": "Authorization lifetime in seconds (60 to 7 days)."},
            }
        ),
        "annotations": _annotations(read_only=False),
    },
    {
        "name": "oae_authorization_status",
        "title": "Authorization status",
        "description": "Get the status of a worker authorization (pending/approved/rejected/revoked/expired).",
        "inputSchema": _schema(
            {"authorization_id": _string("Worker authorization ID.", max_length=120)},
            ["authorization_id"]),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_approve_authorization",
        "title": "Approve build authorization",
        "description": (
            "Approve a pending build authorization. Consequential: this grants build authority. "
            "Requires an approver/owner key belonging to a different principal than the requester. "
            "Configure a separate MCP server entry with the approver key; never approve your own request."
        ),
        "inputSchema": _schema(
            {
                "authorization_id": _string("Worker authorization ID.", max_length=120),
                "decision_reason": _string("Optional redacted reason recorded with the decision.",
                                           max_length=500),
            },
            ["authorization_id"],
        ),
        "annotations": _annotations(read_only=False, destructive=True),
    },
    {
        "name": "oae_revoke_authorization",
        "title": "Revoke build authorization",
        "description": "Revoke a worker authorization so it can no longer authorize build execution. Requires an approver/owner key.",
        "inputSchema": _schema(
            {"authorization_id": _string("Worker authorization ID.", max_length=120)},
            ["authorization_id"]),
        "annotations": _annotations(read_only=False, destructive=True, idempotent=True),
    },
    {
        "name": "oae_list_connected_tools",
        "title": "List connected tools",
        "description": "List this tenant's connected tool sources (external MCP servers, GitHub, HTTP/API, web) and their discovered tools. Credentials are never returned.",
        "inputSchema": _schema({}),
        "annotations": _annotations(read_only=True, idempotent=True, open_world=False),
    },
    {
        "name": "oae_call_connected_tool",
        "title": "Call a connected tool",
        "description": "Call a tool on a connected source. Read tools execute; write tools return awaiting_approval and only run after a human approver approves in OAE.",
        "inputSchema": _schema(
            {"connection_id": _string("Tool connection ID.", max_length=120),
             "tool_name": _string("Tool name on that connection.", max_length=128),
             "arguments": {"type": "object", "description": "Tool arguments object."}},
            ["connection_id", "tool_name"]),
        "annotations": _annotations(read_only=False, destructive=True),
    },
    {"name": "oae_list_skills", "title": "List/search skills",
     "description": "Search OAE's bundled governed skill registry (74 NSOS skills) and see which are installed for this workspace. Before a build or specialist task, search and install relevant skills first.",
     "inputSchema": _schema({"query": _string("Search words, e.g. mobile design security.", max_length=500)}),
     "annotations": _annotations(read_only=True, idempotent=True, open_world=False)},
    {"name": "oae_install_skill", "title": "Install skill",
     "description": "Install (enable) a registry skill's guidance for this workspace by slug. Guidance only; skill scripts are never executed.",
     "inputSchema": _schema({"slug": _string("Skill slug from oae_list_skills.", max_length=200)}, ["slug"]),
     "annotations": _annotations(read_only=False, idempotent=True, open_world=False)},
    {"name": "oae_recommend_skills", "title": "Recommend and install skills for a task",
     "description": "Given a task prompt, recommend and auto-install the relevant registry skills for this workspace. Call this before building.",
     "inputSchema": _schema({"prompt": _string("Task prompt.", max_length=4000)}, ["prompt"]),
     "annotations": _annotations(read_only=False, idempotent=True, open_world=False)},
]

TOOL_NAMES = tuple(tool["name"] for tool in TOOLS)
_TOOLS_BY_NAME = {tool["name"]: tool for tool in TOOLS}


def _check_args(name: str, args: dict[str, Any]) -> None:
    allowed = set(_TOOLS_BY_NAME[name]["inputSchema"]["properties"])
    unknown = sorted(set(args) - allowed)
    if unknown:
        raise ToolInputError(f"Unknown argument(s) for {name}: {', '.join(unknown)}")
    for required in _TOOLS_BY_NAME[name]["inputSchema"]["required"]:
        if args.get(required) in (None, ""):
            raise ToolInputError(f"{name} requires argument '{required}'")


def _limit(args: dict[str, Any]) -> int:
    value = args.get("limit", 25)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100:
        raise ToolInputError("limit must be an integer between 1 and 100")
    return value


def _optional_str(args: dict[str, Any], key: str, *, max_length: int = 500) -> str | None:
    value = args.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip() or len(value) > max_length:
        raise ToolInputError(f"{key} must be a non-empty string of at most {max_length} characters")
    return value.strip()


def _required_str(args: dict[str, Any], key: str, *, max_length: int = 500) -> str:
    value = _optional_str(args, key, max_length=max_length)
    if value is None:
        raise ToolInputError(f"'{key}' is required")
    return value


def _validate_payload(payload: Any) -> dict[str, Any]:
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise ToolInputError("payload must be an object")
    for key in payload:
        if not isinstance(key, str) or key.startswith("_"):
            raise ToolInputError("payload keys must be strings and must not start with '_'")
    if len(json.dumps(payload).encode("utf-8")) > _MAX_PAYLOAD_BYTES:
        raise ToolInputError("payload exceeds the 64 KiB MCP limit")
    return payload


def call_tool(
    client: OaeToolClient,
    name: str,
    arguments: dict[str, Any] | None,
    *,
    sleep: Callable[[float], None] = time.sleep,
) -> Any:
    """Dispatch one tool call. Raises ToolInputError/OaeApiError on failure."""
    if name not in _TOOLS_BY_NAME:
        raise ToolInputError(f"Unknown tool: {name}")
    args = arguments or {}
    if not isinstance(args, dict):
        raise ToolInputError("Tool arguments must be an object")
    _check_args(name, args)

    if name == "oae_health":
        return client.health()
    if name == "oae_whoami":
        return client.whoami()
    if name == "oae_list_repositories":
        return client.list_repositories(limit=_limit(args), cursor=_optional_str(args, "cursor", max_length=512))
    if name == "oae_register_repository":
        external_id = _required_str(args, "external_id", max_length=200)
        if not _GITHUB_EXTERNAL_ID.match(external_id):
            raise ToolInputError("external_id must look like 'owner/repository'")
        branch = _optional_str(args, "default_branch", max_length=255) or "main"
        if not _BRANCH.match(branch):
            raise ToolInputError("default_branch is not a valid branch name")
        body: dict[str, Any] = {
            "provider": "github",
            "external_id": external_id,
            "clone_url": f"https://github.com/{external_id}.git",
            "default_branch": branch,
        }
        credential_ref = _optional_str(args, "credential_ref", max_length=500)
        if credential_ref:
            body["credential_ref"] = credential_ref
        return client.register_repository(body)
    if name == "oae_pin_repository_revision":
        commit_sha = _required_str(args, "commit_sha", max_length=40)
        if not _SHA40.match(commit_sha):
            raise ToolInputError("commit_sha must be a 40-character hex SHA")
        body = {"commit_sha": commit_sha.lower()}
        tree_sha = _optional_str(args, "tree_sha", max_length=40)
        if tree_sha:
            if not _SHA40.match(tree_sha):
                raise ToolInputError("tree_sha must be a 40-character hex SHA")
            body["tree_sha"] = tree_sha.lower()
        branch_name = _optional_str(args, "branch_name", max_length=255)
        if branch_name:
            if not _BRANCH.match(branch_name):
                raise ToolInputError("branch_name is not a valid branch name")
            body["branch_name"] = branch_name
        manifest = _optional_str(args, "manifest_sha256", max_length=64)
        if manifest:
            if not _SHA256.match(manifest):
                raise ToolInputError("manifest_sha256 must be a 64-character hex digest")
            body["manifest_sha256"] = manifest.lower()
        return client.pin_revision(_required_str(args, "repository_id", max_length=120), body)
    if name == "oae_analyze_repository":
        url = _required_str(args, "repository_url", max_length=500).rstrip("/")
        if not _GITHUB_REPO_URL.match(url):
            raise ToolInputError("repository_url must be https://github.com/<owner>/<repository>")
        body = {"operation": "analyze", "payload": {"repository_url": url}}
        idempotency_key = _optional_str(args, "idempotency_key", max_length=200)
        if idempotency_key:
            body["idempotency_key"] = idempotency_key
        return client.create_job(body)
    if name == "oae_create_mission":
        operation = _required_str(args, "operation", max_length=20)
        if operation not in {"analyze", "review", "verify", "build"}:
            raise ToolInputError("operation must be one of analyze, review, verify, build")
        authorization_id = _optional_str(args, "authorization_id", max_length=120)
        if operation == "build" and not authorization_id:
            raise ToolInputError(
                "build missions require authorization_id from an approved authorization "
                "(see oae_request_authorization); ungoverned build execution is refused"
            )
        priority = args.get("priority", 100)
        if isinstance(priority, bool) or not isinstance(priority, int) or not 0 <= priority <= 1000:
            raise ToolInputError("priority must be an integer between 0 and 1000")
        body = {"operation": operation, "payload": _validate_payload(args.get("payload")), "priority": priority}
        for key in ("workspace_id", "idempotency_key"):
            value = _optional_str(args, key, max_length=200 if key == "idempotency_key" else 120)
            if value:
                body[key] = value
        if authorization_id:
            body["authorization_id"] = authorization_id
        return client.create_job(body)
    if name == "oae_list_missions":
        return client.list_jobs(limit=_limit(args), cursor=_optional_str(args, "cursor", max_length=512))
    if name == "oae_mission_status":
        mission_id = _required_str(args, "mission_id", max_length=120)
        wait = args.get("wait_seconds", 0)
        if isinstance(wait, bool) or not isinstance(wait, int) or not 0 <= wait <= 60:
            raise ToolInputError("wait_seconds must be an integer between 0 and 60")
        result = client.get_job(mission_id)
        waited = 0
        while (
            wait > 0
            and waited < wait
            and isinstance(result, dict)
            and str(result.get("status", "")).lower() not in _TERMINAL_STATUSES
        ):
            step = min(2, wait - waited)
            sleep(step)
            waited += step
            result = client.get_job(mission_id)
        return result
    if name == "oae_mission_evidence":
        mission = client.get_job(_required_str(args, "mission_id", max_length=120))
        if not isinstance(mission, dict):
            raise OaeApiError("Unexpected mission response from the OAE API.")
        result = mission.get("result") if isinstance(mission.get("result"), dict) else None
        return {
            "mission_id": mission.get("id"),
            "status": mission.get("status"),
            "operation": mission.get("operation"),
            "created_at": mission.get("created_at"),
            "updated_at": mission.get("updated_at"),
            "schema_version": result.get("schema_version") if result else None,
            "summary": result.get("summary") if result else None,
            "repository": result.get("repository") if result else None,
            "evidence": result.get("evidence") if result else None,
            "error": result.get("error") if result else None,
        }
    if name == "oae_list_workspaces":
        return client.list_workspaces(
            limit=_limit(args),
            cursor=_optional_str(args, "cursor", max_length=512),
            repository_id=_optional_str(args, "repository_id", max_length=120),
        )
    if name == "oae_request_authorization":
        scope = args.get("scope") or {}
        if not isinstance(scope, dict) or len(scope) > 20 or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in scope.items()
        ):
            raise ToolInputError("scope must be an object of at most 20 string-to-string entries")
        expires = args.get("expires_in_seconds", 3600)
        if isinstance(expires, bool) or not isinstance(expires, int) or not 60 <= expires <= 604800:
            raise ToolInputError("expires_in_seconds must be an integer between 60 and 604800")
        return client.request_authorization(
            {"operation": "build", "scope": scope, "expires_in_seconds": expires})
    if name == "oae_authorization_status":
        return client.get_authorization(_required_str(args, "authorization_id", max_length=120))
    if name == "oae_approve_authorization":
        body = {}
        reason = _optional_str(args, "decision_reason", max_length=500)
        if reason:
            body["decision_reason_redacted"] = reason
        return client.approve_authorization(
            _required_str(args, "authorization_id", max_length=120), body)
    if name == "oae_list_connected_tools":
        return client.list_tool_connections()
    if name == "oae_call_connected_tool":
        return client.call_connected_tool(
            _required_str(args, "connection_id", max_length=120),
            _required_str(args, "tool_name", max_length=128),
            _validate_payload(args.get("arguments")),
        )
    if name == "oae_list_skills":
        return client.list_skills(_optional_str(args, "query", max_length=500) or "")
    if name == "oae_install_skill":
        return client.install_skill(_required_str(args, "slug", max_length=200))
    if name == "oae_recommend_skills":
        return client.recommend_skills(_required_str(args, "prompt", max_length=4000))
    if name == "oae_revoke_authorization":
        return client.revoke_authorization(_required_str(args, "authorization_id", max_length=120))
    raise ToolInputError(f"Unknown tool: {name}")  # pragma: no cover - guarded above
