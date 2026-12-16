# OAE MCP server

OAE ships a [Model Context Protocol](https://modelcontextprotocol.io) server so
AI tools such as Claude can work through OAE's governed engineering loop —
**understand → plan → authorize → execute → verify → preserve evidence** —
instead of receiving unrestricted shell or filesystem access.

The server is a thin, authenticated client of the existing OAE HTTP API. It
never touches the database, the filesystem, or a shell. Tenant isolation,
principal roles, rate limits, and worker-authorization checks remain
server-side, exactly as for any other API client. It is implemented with the
Python standard library only (newline-delimited JSON-RPC 2.0 over stdio), so
it adds no new dependency or supply-chain surface.

Machine-readable summary: [`mcp-manifest.json`](../mcp-manifest.json).
Example client configs: [`examples/mcp/`](../examples/mcp/).

## Tools

| Tool | What it does | Key role | Read-only |
|---|---|---|:---:|
| `oae_health` | API/database health | none | ✅ |
| `oae_whoami` | Tenant identity bound to the configured key | any | ✅ |
| `oae_list_repositories` | List tenant-registered repositories | any | ✅ |
| `oae_register_repository` | Register a GitHub repository (external credential reference only, never a raw token) | operator/owner | |
| `oae_pin_repository_revision` | Pin an immutable observed commit revision | operator/owner | |
| `oae_analyze_repository` | Queue a read-only public-repository analysis mission | operator/owner | |
| `oae_create_mission` | Queue an `analyze`/`review`/`verify`/`build` mission | operator/owner | |
| `oae_list_missions` | List recent tenant missions | any | ✅ |
| `oae_mission_status` | Mission status/result, optionally waiting (≤60s) for completion | any | ✅ |
| `oae_mission_evidence` | Persisted evidence envelope for a mission | any | ✅ |
| `oae_list_workspaces` | List tenant workspaces | any | ✅ |
| `oae_request_authorization` | Request governed build authority | operator/owner | |
| `oae_authorization_status` | Authorization status | any | ✅ |
| `oae_approve_authorization` | Approve a pending authorization (**different principal** than requester) | approver/owner | |
| `oae_revoke_authorization` | Revoke an authorization | approver/owner | |

Deliberately **not** exposed: shell/exec, filesystem access, arbitrary HTTP,
tenant creation, and principal-key minting/revocation. An AI client gets the
bounded authority of the key it was configured with — nothing more.

### Governance rules enforced in the tool layer

- `build` missions without an `authorization_id` are refused before any API
  call; the API independently rejects unapproved/expired/revoked authority.
- Authorization approval must come from a different principal than the
  requester (self-approval is rejected server-side). Configure approval as a
  **separate MCP server entry with an approver key**, ideally used by a human
  or a separate client — never let the requesting agent approve itself.
- Mission payloads are size-capped (64 KiB) and may not contain
  `_`-prefixed keys (reserved for server-side injection).
- `oae_mission_evidence` reports evidence exactly as persisted. An unfinished
  mission returns `evidence: null`; clients must not present queued/running
  work as completed or invent results.

## Configuration

| Environment variable | Required | Meaning |
|---|:---:|---|
| `OAE_BASE_URL` | no (default `http://127.0.0.1:8000`) | OAE API base URL. HTTPS is required except for localhost; embedded credentials/query strings are rejected. |
| `OAE_API_KEY` | yes, for authenticated tools | Tenant/principal API key (shown once by OAE; stored hashed server-side). Use a **viewer** key for read-only access, **operator** to create missions, **approver** only for authorization decisions. |
| `OAE_MCP_TIMEOUT_SECONDS` | no (default `30`) | Per-request timeout, clamped to 1–120s. |

The server starts without a key so hosts can list tools and call
`oae_health`; authenticated tools then return a clear configuration error.
The key is never logged, never echoed in errors, and redirects are refused so
the `Authorization` header cannot be forwarded to another origin. Stdout
carries protocol messages only; diagnostics go to stderr.

Get a key by creating a tenant/workspace in OAE, then (as owner) issuing
least-privilege principal keys via `POST /v1/principal-keys`. See the
[Beta Developer Guide](BETA_DEVELOPER_GUIDE.md).

## Run it directly

```bash
pip install -e .            # provides the oae-mcp entry point
OAE_BASE_URL=https://YOUR-OAE-DOMAIN OAE_API_KEY=... oae-mcp
# or, from a source checkout without installing:
PYTHONPATH=src OAE_BASE_URL=https://YOUR-OAE-DOMAIN OAE_API_KEY=... python -m oae.mcp
```

Smoke test (one JSON-RPC message per line):

```bash
printf '%s\n%s\n%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' \
  '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | PYTHONPATH=src python -m oae.mcp
```

## Claude Desktop

1. Copy [`examples/mcp/claude-desktop.json`](../examples/mcp/claude-desktop.json)
   into `claude_desktop_config.json` (Claude Desktop → Settings → Developer →
   Edit Config; macOS `~/Library/Application Support/Claude/`, Windows
   `%APPDATA%\Claude\`).
2. Replace the absolute paths, `OAE_BASE_URL`, and `OAE_API_KEY`. Claude
   Desktop launches the command directly with no shell, so paths must be
   absolute and `~`/`$VAR` are not expanded.
3. Fully restart Claude Desktop. The `oae` tools should appear in the
   connectors/tools menu.
4. First prompt: *"Use oae_whoami, then analyze https://github.com/psf/requests
   and show me the mission evidence."*

Treat `claude_desktop_config.json` as a secret file (it contains the API key
in plaintext): keep it out of git and restrict its permissions (`chmod 600`
on macOS/Linux).

For Claude Code, use [`examples/mcp/claude-code.mcp.json`](../examples/mcp/claude-code.mcp.json)
as `.mcp.json` in the project (replace the key, or keep the file untracked).

### Separate approver entry (recommended)

Add a second server entry, e.g. `oae-approver`, identical except with an
approver principal key. Keep it disabled/unused in the requesting agent's
client; approval is a human governance act, not a step the requesting model
should perform for itself.

## ChatGPT

ChatGPT **cannot launch a local stdio server**. Custom MCP servers in ChatGPT
are called from OpenAI's infrastructure and require a **public HTTPS
Streamable HTTP endpoint with OAuth** (or OpenAI's Secure MCP Tunnel for
private servers); there is no field for a fixed API key/header. The stdio
server in this repository therefore does **not** connect to ChatGPT directly,
and it must not be exposed publicly without authentication to make it do so.

[`examples/mcp/chatgpt-remote.example.json`](../examples/mcp/chatgpt-remote.example.json)
shows the shape a future hosted OAE remote endpoint would take in the
Responses API `mcp` tool. Shipping that endpoint is a separate, deliberate
step: Streamable HTTP transport, OAuth 2.1 resource-server validation mapping
tokens to OAE tenant principals, per-tool approval (`require_approval:
"always"` for write tools), and the same governed tool definitions reused
from `src/oae/mcp/tools.py`. Until then, Claude Desktop/Code (stdio) are the
supported MCP clients, and ChatGPT users can use the OAE HTTP API directly.

## Protocol notes

- Transport: stdio, newline-delimited JSON-RPC 2.0; stdout is protocol-only.
- Lifecycle: `initialize` → `notifications/initialized` → `ping`,
  `tools/list`, `tools/call`. Protocol versions `2024-11-05`, `2025-03-26`,
  `2025-06-18`, and `2025-11-25` are negotiated.
- Tool results include both text content and `structuredContent`; tool
  failures return `isError: true` with a redacted, human-readable message
  rather than a protocol error, so models can recover.
- Read-only/destructive annotations are set honestly so hosts can gate write
  tools behind user confirmation.

## Tests

```bash
pytest tests/test_mcp_server.py -q
```

Coverage includes lifecycle negotiation, tool-surface governance (no
shell/filesystem/key tools), build-without-authorization refusal, evidence
extraction, authorization route mapping, key-redaction on API errors, base-URL
validation, and manifest/example-config consistency.
