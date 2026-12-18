# Connected tools

OAE can connect external tools and work with them under governance.

## Connect

Workspace → **Connected tools** → choose a kind, name it, add the URL/token,
Connect. OAE tests the connection and discovers its tools.

Kinds: `mcp_http` (any Streamable HTTP MCP server), `github`, `http_api`
(REST base URL), `web` (fetch + search, read-only).

API: `GET /v1/tool-connections/catalog`, `POST|GET /v1/tool-connections`,
`POST /v1/tool-connections/{id}/test`, `GET .../tools`,
`POST .../tools/{tool}/call`, `DELETE /v1/tool-connections/{id}`,
`GET /v1/tool-call-approvals`, `POST /v1/tool-call-approvals/{id}/approve|reject`,
`GET /v1/tool-connection-events`. MCP: `oae_list_connected_tools`,
`oae_call_connected_tool`.

## Governance

- Credentials are encrypted at rest (encrypt-then-MAC, tenant-bound key)
  and never returned by any endpoint or audit event.
- Outbound URLs are SSRF-guarded: https in production, private/loopback
  targets refused, redirects re-validated, timeouts and size caps.
- Read tools run immediately (requester role). Write tools — MCP tools
  without `readOnlyHint: true`, GitHub issue creation, non-GET HTTP —
  return `202 awaiting_approval` and only execute after an approver
  approves. Self-approval is refused except for the tenant owner, and
  that is recorded as `self_approved`.
- Every connect/test/call/decision is an audit event; call arguments are
  hashed, not stored.

## Honest limits

- MCP client is Streamable HTTP only (no stdio subprocess servers).
- No OAuth flow for connecting third-party tools yet; bearer tokens only.
- Web search uses a public HTML endpoint and may degrade; fetch is primary.

## Vercel

Built-in `vercel` kind: connect with a Vercel API token from vercel.com/account/tokens (validated against `/v2/user` on connect and on test — invalid tokens are rejected, never shown as connected; encrypted at rest, never returned). GitHub needs no token for public repositories; a token (github.com/settings/tokens) is validated against `/user` and enables private repos. Connections, conversations and missions are stored server-side per workspace and survive sign-out/in and device change (same workspace key). Read tools: `list_projects`, `list_deployments`, `get_deployment` (optional `team_id`). Write tool: `create_deployment` (name, target preview/production, optional git_source) — approval-gated like all writes. All calls go to the fixed `https://api.vercel.com` host (no user-supplied URL, SSRF-safe).
