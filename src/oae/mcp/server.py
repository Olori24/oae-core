"""OAE MCP server over stdio (newline-delimited JSON-RPC 2.0).

Implemented with the Python standard library only, so the governed tool
surface adds no new dependency, lockfile entry, or supply-chain surface to
OAE. The wire behaviour follows the Model Context Protocol lifecycle:
``initialize`` negotiation, ``notifications/initialized``, ``ping``,
``tools/list``, and ``tools/call``. Stdout carries protocol messages only;
all diagnostics go to stderr and never include the API key.

Run it with ``oae-mcp`` (installed) or ``python -m oae.mcp``. Configuration
comes from the environment: ``OAE_BASE_URL`` and ``OAE_API_KEY`` (see
docs/MCP.md).
"""

from __future__ import annotations

import json
import sys
from typing import Any, TextIO

from oae.mcp.client import OaeApiClient, OaeApiError
from oae.mcp.tools import TOOLS, OaeToolClient, ToolInputError, call_tool

SERVER_NAME = "oae-core"
SERVER_TITLE = "OAE · Open Autonomous Engineer"
SERVER_VERSION = "0.6.0"
# Protocol revisions whose tools lifecycle this server speaks compatibly.
SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[-1]
INSTRUCTIONS = (
    "OAE is a governed engineering control plane. Start with oae_whoami to confirm the "
    "tenant/principal you act as. Analyze before acting: oae_analyze_repository, then "
    "oae_mission_status / oae_mission_evidence. Build missions are consequential and "
    "require an approved authorization (oae_request_authorization, approved by a different "
    "principal). Report evidence exactly as returned; never present a queued or running "
    "mission as completed, and never invent results the evidence does not contain."
)


def _result(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class McpServer:
    """Transport-independent MCP request handler (unit-testable)."""

    def __init__(self, client: OaeToolClient) -> None:
        self.client = client
        self.initialized = False

    def handle(self, message: Any) -> dict[str, Any] | list[dict[str, Any]] | None:
        """Handle one decoded JSON-RPC message; None means no response."""
        if isinstance(message, list):  # legacy batching; answer each entry
            responses: list[dict[str, Any]] = []
            for entry in message:
                handled = self.handle(entry)
                if isinstance(handled, dict):
                    responses.append(handled)
                elif isinstance(handled, list):
                    responses.extend(handled)
            return responses or None
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Invalid Request")
        method = message.get("method")
        request_id = message.get("id")
        is_notification = "id" not in message
        if not isinstance(method, str):
            return None if is_notification else _error(request_id, -32600, "Invalid Request")
        params = message.get("params") or {}
        if not isinstance(params, dict):
            return None if is_notification else _error(request_id, -32602, "Invalid params")

        if method == "notifications/initialized" or method.startswith("notifications/"):
            if method == "notifications/initialized":
                self.initialized = True
            return None
        if is_notification:
            return None

        if method == "initialize":
            requested = params.get("protocolVersion")
            version = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else LATEST_PROTOCOL_VERSION
            return _result(request_id, {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": SERVER_VERSION},
                "instructions": INSTRUCTIONS,
            })
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, {"tools": TOOLS})
        if method == "tools/call":
            return self._call_tool(request_id, params)
        return _error(request_id, -32601, f"Method not found: {method}")

    def _call_tool(self, request_id: Any, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str) or not name:
            return _error(request_id, -32602, "tools/call requires a tool name")
        arguments = params.get("arguments") or {}
        try:
            output = call_tool(self.client, name, arguments)
        except (ToolInputError, OaeApiError) as exc:
            return _result(request_id, {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            })
        except Exception as exc:  # never leak internals or crash the session
            print(f"oae-mcp: unexpected tool error ({type(exc).__name__})", file=sys.stderr)
            return _result(request_id, {
                "content": [{"type": "text", "text": "Unexpected OAE MCP server error."}],
                "isError": True,
            })
        structured = output if isinstance(output, dict) else {"items": output}
        return _result(request_id, {
            "content": [{"type": "text", "text": json.dumps(output, indent=2, default=str)}],
            "structuredContent": structured,
            "isError": False,
        })


def run_stdio(
    server: McpServer,
    *,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    source = stdin if stdin is not None else sys.stdin
    sink = stdout if stdout is not None else sys.stdout
    for line in source:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            sink.write(json.dumps(_error(None, -32700, "Parse error")) + "\n")
            sink.flush()
            continue
        response = server.handle(message)
        if response is not None:
            sink.write(json.dumps(response, separators=(",", ":")) + "\n")
            sink.flush()
    return 0


def main() -> int:
    try:
        client = OaeApiClient.from_env()
    except ValueError as exc:
        print(f"oae-mcp: configuration error: {exc}", file=sys.stderr)
        return 2
    print(
        f"oae-mcp {SERVER_VERSION} serving governed OAE tools over stdio "
        f"(API: {client.base_url}, key configured: {bool(client.api_key)})",
        file=sys.stderr,
    )
    return run_stdio(McpServer(client))


if __name__ == "__main__":
    raise SystemExit(main())
