"""Allow ``python -m oae.mcp`` to start the stdio MCP server."""

from oae.mcp.server import main

if __name__ == "__main__":
    raise SystemExit(main())
