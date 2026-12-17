# OAE MCP server

OAE ships a [Model Context Protocol](https://modelcontextprotocol.io) server so
AI tools such as Claude can work through OAE's governed engineering loop —
**understand → plan → authorize → execute → verify → preserve evidence** —
instead of receiving unrestricted shell or filesystem access.

Two transports expose the identical governed tool surface:

- **stdio** (`oae-mcp` / `python -m oae.mcp`): a thin, authenticated client
  of the OAE HTTP API for local hosts such as Claude Desktop/Code.
  Implemented with the Python standard library only (newline-delimited
  JSON-RPC 2.0), so it adds no new dependency or supply-chain surface.
- **Streamable HTTP** (`POST /mcp` on the API itself, e.g.
  `https://oae.nsos.top/mcp`): stateless JSON-RPC for remote clients,
  authenticated with the same tenant/principal API key as a bearer token.
  Tool calls dispatch in-process to the same route handlers with the
  authenticated principal, so there is no second, weaker code path.

Neither transport touches the filesystem or a shell, and neither adds a
database tool. Tenant isolation, principal roles, rate limits, and
worker-authorization checks remain server-side, exactly as for any other
API client.

Submission pack (listing copy, reviewer test prompts, privacy, honest
OAuth status): [MCP_SUBMISSION.md](MCP_SUBMISSION.md) ·
[PRIVACY.md](PRIVACY.md).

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

## Remote MCP over Streamable HTTP (`POST /mcp`)

The API serves MCP directly at `POST /mcp` (production:
`https://oae.nsos.top/mcp`). One JSON-RPC message per POST; notifications
return `202` with no body, requests return a single JSON-RPC response
object (no SSE stream is offered, so `GET`/`DELETE /mcp` return `405`,
as the Streamable HTTP spec permits). The transport is **stateless**: no
`Mcp-Session-Id` is issued or required, and JSON-RPC batching is rejected
(removed from MCP in 2025-06-18). Bodies are capped at 256 KiB,
`Content-Type: application/json` is required, an unsupported
`MCP-Protocol-Version` header returns `400`, and requests are rate-limited
per tenant with the control-plane budget.

**Authentication is required on every request**, including `initialize`
and `tools/list` (so `oae_health` is also authenticated over HTTP, unlike
stdio): `Authorization: Bearer <tenant/principal API key>`. Use a viewer
key for read-only access, operator to create missions, approver only for
authorization decisions — the same least-privilege rules as stdio, and
keep the approver key in a separate client entry. Unauthenticated requests
return `401` with a `WWW-Authenticate: Bearer resource_metadata="..."`
challenge pointing at the discovery document below.

```bash
curl -s https://oae.nsos.top/mcp \
  -H "Authorization: Bearer $OAE_API_KEY" \
  -H "Content-Type: application/json" \
  -H "Accept: application/json, text/event-stream" \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Clients that can send a static bearer header work today, for example
Claude Code remote MCP ([`examples/mcp/claude-code-remote.mcp.json`](../examples/mcp/claude-code-remote.mcp.json),
key via the `OAE_API_KEY` environment variable), MCP Inspector, or an API
`mcp` tool with an `authorization` value
([`examples/mcp/chatgpt-remote.example.json`](../examples/mcp/chatgpt-remote.example.json);
keep `require_approval: "always"` so write tools stay human-gated).

Operators: set `PUBLIC_BASE_URL=https://oae.nsos.top` in production so
discovery metadata and the auth challenge use the canonical origin rather
than a Host header behind a TLS-terminating proxy. Optionally set
`MCP_ALLOWED_ORIGINS` to lock browser-origin callers to an allowlist;
empty allows any Origin to *present* a bearer key (remote MCP clients are
usually server-side and send varying/no Origin, and there is no
cookie/ambient auth to abuse).

### OAuth — authorization server live in code

OAE is its own OAuth 2.1 authorization server (`src/oae/api/oauth.py`):

- `GET /.well-known/oauth-protected-resource` (RFC 9728) names this origin
  in `authorization_servers`; `GET /.well-known/oauth-authorization-server`
  (RFC 8414) publishes the endpoints below.
- `POST /oauth/register` — dynamic client registration (RFC 7591). Public
  clients (`token_endpoint_auth_method: "none"`, the Claude/ChatGPT
  connector shape) or confidential clients with a hashed secret.
  Redirect URIs must be https (http only for loopback) and are
  exact-matched at authorize time.
- `GET/POST /oauth/authorize` — authorization code + **mandatory PKCE
  S256**. The consent screen authenticates with the user's existing
  workspace API key (no new passwords) and binds the grant to that
  tenant/principal/role; granted scopes are capped by the key's role
  (viewer `oae:read`, operator `+oae:write`, approver/owner
  `+oae:approve`).
- `POST /oauth/token` — code exchange (single-use, 5-minute codes) and
  refresh-token rotation with reuse detection (presenting a rotated
  refresh token revokes the whole grant family). Access tokens live
  1 hour; every secret is stored only as an HMAC hash.
- `POST /oauth/revoke` (RFC 7009) and `POST /oauth/introspect`
  (RFC 7662, client credentials or a workspace API key).
- `POST /mcp` accepts OAuth access tokens with per-tool scope
  enforcement (`403` + `WWW-Authenticate: Bearer error="insufficient_scope"`);
  tenant API keys keep working unchanged. OAuth tokens can never manage
  workspace keys.

**Connecting Claude.ai / ChatGPT:** add a custom connector pointing at
`https://oae.nsos.top/mcp`. The client discovers the authorization
server, registers itself, and sends the user to the OAE consent screen,
where they paste a workspace API key and approve the requested scopes.
Directory submission is still a separate step — see the checklist in
[MCP_SUBMISSION.md](MCP_SUBMISSION.md) (live-flow proof in each client,
privacy finalization, logo/support assets).

## Protocol notes

- Transports: stdio (newline-delimited JSON-RPC 2.0; stdout is
  protocol-only) and stateless Streamable HTTP (`POST /mcp`, JSON
  responses, notifications `202`, `GET`/`DELETE` `405`).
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
pytest tests/test_mcp_server.py tests/test_mcp_http.py -q
```

Coverage includes lifecycle negotiation, tool-surface governance (no
shell/filesystem/key tools), build-without-authorization refusal, evidence
extraction, authorization route mapping, key-redaction on API errors, base-URL
validation, manifest/example-config consistency, and for HTTP: bearer
auth + discovery challenge, tenant isolation, viewer/operator role
enforcement, protocol guards (405/406/413/415, batching, protocol-version
header), Origin allowlist, per-tenant rate limiting, and honest OAuth
metadata.
