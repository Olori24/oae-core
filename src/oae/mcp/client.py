"""HTTP client used by the OAE MCP server.

The MCP server is deliberately a thin, governed client of the existing OAE
HTTP API. It never touches the database, the filesystem, or a shell directly:
tenant isolation, principal roles, rate limits, and worker-authorization
checks all stay server-side in the API, exactly as they do for any other
client. The only credential it holds is the tenant/principal API key supplied
through the environment by the MCP host (for example Claude Desktop).
"""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:8000"
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# (method, url, headers, body, timeout) -> (status, headers, body)
Transport = Callable[[str, str, Mapping[str, str], bytes | None, float], "tuple[int, Mapping[str, str], bytes]"]


class OaeApiError(RuntimeError):
    """An error that is safe to surface to an MCP client (no secrets)."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def validate_base_url(value: str) -> str:
    """Return a normalized base URL or raise ``ValueError``.

    HTTPS is required for anything except a loopback development API, and
    credentials/query strings/fragments are rejected so a key can never be
    smuggled into (or leaked through) the configured URL.
    """
    raw = (value or "").strip()
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("OAE_BASE_URL must be an http(s) URL with a host")
    if parsed.username or parsed.password:
        raise ValueError("OAE_BASE_URL must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("OAE_BASE_URL must not contain a query string or fragment")
    if parsed.scheme == "http" and parsed.hostname not in _LOCAL_HOSTS:
        raise ValueError("OAE_BASE_URL must use HTTPS unless it points at localhost")
    return raw.rstrip("/")


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the Authorization header can never be forwarded."""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        return None


def _urllib_transport(
    method: str,
    url: str,
    headers: Mapping[str, str],
    body: bytes | None,
    timeout: float,
) -> tuple[int, Mapping[str, str], bytes]:
    request = urllib.request.Request(url, data=body, method=method, headers=dict(headers))
    opener = urllib.request.build_opener(_NoRedirectHandler)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status, dict(response.headers.items()), response.read(MAX_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers.items()) if exc.headers else {}, exc.read(MAX_RESPONSE_BYTES + 1)
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise OaeApiError(f"Could not reach the OAE API ({type(exc).__name__}).") from exc


@dataclass
class OaeApiClient:
    base_url: str = DEFAULT_BASE_URL
    api_key: str | None = None
    timeout_seconds: float = 30.0
    transport: Transport = field(default=_urllib_transport, repr=False)

    def __post_init__(self) -> None:
        self.base_url = validate_base_url(self.base_url)
        self.timeout_seconds = min(max(float(self.timeout_seconds), 1.0), 120.0)
        if self.api_key is not None:
            self.api_key = self.api_key.strip() or None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "OaeApiClient":
        source = os.environ if env is None else env
        timeout_raw = source.get("OAE_MCP_TIMEOUT_SECONDS", "30")
        try:
            timeout = float(timeout_raw)
        except ValueError:
            timeout = 30.0
        return cls(
            base_url=source.get("OAE_BASE_URL", DEFAULT_BASE_URL),
            api_key=source.get("OAE_API_KEY"),
            timeout_seconds=timeout,
        )

    def _redact(self, text: str) -> str:
        if self.api_key:
            text = text.replace(self.api_key, "[redacted]")
        return text[:1000]

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        query: Mapping[str, Any] | None = None,
        authenticated: bool = True,
    ) -> Any:
        if authenticated and not self.api_key:
            raise OaeApiError(
                "OAE_API_KEY is not configured for this MCP server. "
                "Set it in the MCP host configuration (env) to a tenant/principal API key; "
                "use a viewer key for read-only access or an operator key to create missions."
            )
        url = self.base_url + path
        if query:
            clean = {k: v for k, v in query.items() if v is not None}
            if clean:
                url += "?" + urllib.parse.urlencode(clean)
        headers: dict[str, str] = {"Accept": "application/json", "User-Agent": "oae-mcp/0.6.0"}
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if authenticated and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        status, _response_headers, raw = self.transport(
            method, url, headers, payload, self.timeout_seconds
        )
        if len(raw) > MAX_RESPONSE_BYTES:
            raise OaeApiError("OAE API response exceeded the MCP size limit.", status=status)
        text = raw.decode("utf-8", errors="replace").strip()
        parsed: Any = None
        if text:
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                parsed = None
        if 200 <= status < 300:
            return parsed if parsed is not None else {"status": status}
        detail = ""
        if isinstance(parsed, dict):
            raw_detail = parsed.get("detail") or parsed.get("error") or parsed.get("message")
            if isinstance(raw_detail, str):
                detail = raw_detail
            elif raw_detail is not None:
                detail = json.dumps(raw_detail)[:500]
        message = f"OAE API returned HTTP {status}"
        if detail:
            message += f": {self._redact(detail)}"
        raise OaeApiError(message, status=status)

    # -- Endpoint helpers (one per governed API route) ---------------------
    def health(self) -> Any:
        return self.request("GET", "/health", authenticated=False)

    def whoami(self) -> Any:
        return self.request("GET", "/v1/me")

    def list_repositories(self, *, limit: int, cursor: str | None) -> Any:
        return self.request("GET", "/v1/repositories", query={"limit": limit, "after": cursor})

    def register_repository(self, body: dict[str, Any]) -> Any:
        return self.request("POST", "/v1/repositories", body=body)

    def pin_revision(self, repository_id: str, body: dict[str, Any]) -> Any:
        rid = urllib.parse.quote(repository_id, safe="")
        return self.request("POST", f"/v1/repositories/{rid}/revisions", body=body)

    def create_job(self, body: dict[str, Any]) -> Any:
        return self.request("POST", "/v1/jobs", body=body)

    def list_jobs(self, *, limit: int, cursor: str | None) -> Any:
        return self.request("GET", "/v1/jobs", query={"limit": limit, "after": cursor})

    def get_job(self, job_id: str) -> Any:
        return self.request("GET", f"/v1/jobs/{urllib.parse.quote(job_id, safe='')}")

    def list_workspaces(self, *, limit: int, cursor: str | None, repository_id: str | None) -> Any:
        return self.request(
            "GET",
            "/v1/workspaces",
            query={"limit": limit, "after": cursor, "repository_id": repository_id},
        )

    def request_authorization(self, body: dict[str, Any]) -> Any:
        return self.request("POST", "/v1/worker-authorizations", body=body)

    def get_authorization(self, authorization_id: str) -> Any:
        aid = urllib.parse.quote(authorization_id, safe="")
        return self.request("GET", f"/v1/worker-authorizations/{aid}")

    def approve_authorization(self, authorization_id: str, body: dict[str, Any]) -> Any:
        aid = urllib.parse.quote(authorization_id, safe="")
        return self.request("POST", f"/v1/worker-authorizations/{aid}/approve", body=body)

    def revoke_authorization(self, authorization_id: str) -> Any:
        aid = urllib.parse.quote(authorization_id, safe="")
        return self.request("POST", f"/v1/worker-authorizations/{aid}/revoke", body={})

    def list_tool_connections(self) -> Any:
        return self.request("GET", "/v1/tool-connections")

    def call_connected_tool(self, connection_id: str, tool_name: str, arguments: dict[str, Any]) -> Any:
        cid = urllib.parse.quote(connection_id, safe="")
        tool = urllib.parse.quote(tool_name, safe="")
        return self.request("POST", f"/v1/tool-connections/{cid}/tools/{tool}/call",
                            body={"arguments": arguments})

    def list_skills(self, query: str) -> Any:
        q = urllib.parse.quote(query)
        return self.request("GET", f"/v1/skills?q={q}&limit=50")

    def install_skill(self, slug: str) -> Any:
        return self.request("POST", f"/v1/skills/{urllib.parse.quote(slug, safe='')}/install", body={})

    def recommend_skills(self, prompt: str) -> Any:
        return self.request("POST", "/v1/skills/recommend", body={"prompt": prompt, "auto_install": True})
