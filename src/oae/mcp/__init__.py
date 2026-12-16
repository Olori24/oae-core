"""Governed Model Context Protocol (MCP) server for OAE. See docs/MCP.md."""

from oae.mcp.client import OaeApiClient, OaeApiError
from oae.mcp.server import McpServer, main, run_stdio
from oae.mcp.tools import TOOL_NAMES, TOOLS, call_tool

__all__ = [
    "TOOL_NAMES",
    "TOOLS",
    "McpServer",
    "OaeApiClient",
    "OaeApiError",
    "call_tool",
    "main",
    "run_stdio",
]
