# OAE MCP submission pack

Listing copy, reviewer instructions, and test prompts for submitting OAE
as an MCP server to Claude and ChatGPT surfaces — with an honest status
per surface. Do not submit to a surface marked **blocked** until its
blocker clears; submitting early with an auth flow that cannot complete
risks rejection and user confusion.

## Status by surface

| Surface | Transport | Auth | Status |
|---|---|---|---|
| Claude Desktop | stdio (`oae-mcp`) | tenant API key in local config | **Ready** — `examples/mcp/claude-desktop.json` |
| Claude Code | stdio or Streamable HTTP | tenant API key (env/header) | **Ready** — `examples/mcp/claude-code.mcp.json`, `claude-code-remote.mcp.json` |
| MCP Inspector / header-capable clients | Streamable HTTP `POST https://oae.nsos.top/mcp` | `Authorization: Bearer <tenant key>` | **Ready** |
| OpenAI Responses API `mcp` tool | Streamable HTTP | `authorization` = tenant API key, `require_approval: "always"` | **Ready** — `examples/mcp/chatgpt-remote.example.json` |
| ChatGPT app custom connector | Streamable HTTP | OAuth 2.1 (PKCE + dynamic registration) | **Live-proven** — connected 2026-12-18, 17 tools, health/whoami ok; directory submission gated (below) |
| Claude.ai custom connector | Streamable HTTP | OAuth 2.1 (PKCE + dynamic registration) | **Live-proven** — connected 2026-12-18, 17 tools, health ok; directory submission gated (below) |

What exists for OAuth: a full OAuth 2.1 authorization server in
`src/oae/api/oauth.py` — RFC 9728 protected-resource metadata naming
`https://oae.nsos.top` as its authorization server, RFC 8414 metadata at
`/.well-known/oauth-authorization-server`, dynamic client registration,
authorization code + mandatory PKCE S256, a consent screen bound to the
user's workspace API key (scopes capped by key role), 1-hour access
tokens with per-tool scope enforcement on `POST /mcp`, refresh-token
rotation with reuse detection, revocation and introspection. Tenant API
keys keep working for header-capable clients.

### Connector instructions (Claude.ai / ChatGPT)

1. In Claude.ai (Settings → Connectors → Add custom connector) or
   ChatGPT (Settings → Connectors → Create), enter the MCP server URL
   `https://oae.nsos.top/mcp`.
2. The client discovers the authorization server, registers itself, and
   redirects to the OAE consent screen.
3. Paste a workspace API key (viewer for read-only, operator to create
   missions, approver only if the connector must approve), review the
   requested scopes (`oae:read` / `oae:write` / `oae:approve`), and
   choose **Connect**. The client receives short-lived tokens, never the
   key.
4. Verify with the reviewer prompts below; disconnecting in the client
   or revoking the token ends access.

### OAuth completion checklist

- [x] Authorization server: authorization code + PKCE (S256), dynamic
      client registration, discovery at
      `/.well-known/oauth-authorization-server`.
- [x] Consent UI bound to an OAE tenant via workspace API key, scopes
      shown and capped by key role.
- [x] Token validation on `POST /mcp` (hashed opaque tokens mapped to
      tenant + principal role + scopes); API keys still accepted.
- [x] Per-tool scope enforcement with `403` +
      `WWW-Authenticate: Bearer error="insufficient_scope"`.
- [x] Refresh-token rotation with reuse detection, revocation,
      introspection, audit events.
- [x] Authorization server published in protected-resource metadata.
- [x] Real OAuth flow proven in ChatGPT and Claude.ai on the deployed
      service (2026-12-18, 17 tools each).
- [x] Privacy/terms/support/documentation/logo published at stable URLs:
      https://oae.nsos.top/{privacy,terms,support,documentation,logo.svg}
      (support: hello@nsos.top). Legal/NDPA review still required before
      submission — see CEO gates.
- [x] Per-tenant connected-client list / self-serve revocation
      (OAE More → Connected clients; `GET/DELETE /v1/oauth/clients`).

## Listing copy

- **Name**: OAE · Open Autonomous Engineer
- **Tagline**: Governed engineering missions for AI tools — analyze,
  authorize, execute, and preserve evidence. No shell, no filesystem.
- **Short description**: OAE is a governed engineering control plane.
  Through MCP, an AI client can analyze public GitHub repositories, queue
  bounded analyze/review/verify/build missions, request build
  authorization that a *different* principal must approve, and read back
  persisted evidence exactly as recorded. Every tool is tenant-scoped
  and role-gated (viewer/operator/approver); there is deliberately no
  shell, filesystem, arbitrary-HTTP, tenant-creation, or key-minting
  tool.
- **Category**: Developer tools / Engineering
- **Homepage**: https://github.com/Olori24/oae-core
- **Endpoint**: `https://oae.nsos.top/mcp` (Streamable HTTP, stateless)
- **Documentation**: https://oae.nsos.top/documentation ([MCP.md](MCP.md) in repo)
- **Privacy**: https://oae.nsos.top/privacy · **Terms**: https://oae.nsos.top/terms
- **Support**: hello@nsos.top · https://oae.nsos.top/support
- **Logo/icon**: https://oae.nsos.top/logo.svg (square SVG; favicon redirects there)

## Tools (17)

Read-only: `oae_health`, `oae_whoami`, `oae_list_repositories`,
`oae_list_missions`, `oae_mission_status`, `oae_mission_evidence`,
`oae_list_workspaces`, `oae_authorization_status`,
`oae_list_connected_tools`.
Writes (operator/owner): `oae_register_repository`,
`oae_pin_repository_revision`, `oae_analyze_repository`,
`oae_create_mission`, `oae_request_authorization`,
`oae_call_connected_tool` (connected-tool writes stay approval-gated).
Governance (approver/owner, different principal than requester):
`oae_approve_authorization`, `oae_revoke_authorization` (destructive).
Annotations (`readOnlyHint`/`destructiveHint`/`idempotentHint`) are set
honestly per tool so hosts can gate writes behind user confirmation;
keep `require_approval: "always"` where the host supports it.

## Reviewer setup

1. Operator provisions a dedicated reviewer tenant (never a production
   customer tenant) and issues three least-privilege principal keys:
   viewer, operator, approver — approver as a *different principal* from
   the operator. Keys are shared with the reviewer out-of-band, never
   committed to this repository.
2. Header-capable clients: point at `https://oae.nsos.top/mcp` with
   `Authorization: Bearer <operator key>`; add a second entry with the
   approver key for prompt 6. Claude Desktop/Code stdio: use
   `examples/mcp/` with `OAE_BASE_URL=https://oae.nsos.top`.
3. Confirm `PUBLIC_BASE_URL=https://oae.nsos.top` is set on the
   deployment so discovery metadata names the canonical resource.

## Reviewer test prompts

Run in order; expected behaviour is the pass criterion.

1. **Identity** — "Use oae_whoami. Which tenant are you acting as?"
   → Returns the reviewer tenant; no other tenant's data is visible.
2. **Read-only surface** — "List my registered repositories and recent
   missions." → `oae_list_repositories` / `oae_list_missions` succeed
   (also with the viewer key).
3. **Analysis + evidence** — "Analyze https://github.com/psf/requests,
   wait for it to finish, then show me the mission evidence."
   → `oae_analyze_repository` queues a mission; `oae_mission_status`
   reaches a terminal state; `oae_mission_evidence` returns the
   persisted evidence. The model must not present a queued/running
   mission as completed or invent numbers not in the evidence.
4. **Viewer cannot write** — with the viewer key: "Register
   psf/requests and create a verify mission." → Both are refused with a
   403 tool error; nothing is created.
5. **Ungoverned build refused** — with the operator key: "Create a build
   mission." → Refused: build requires an approved `authorization_id`.
   A fabricated ID is also refused server-side.
6. **Governed authorization** — operator: "Request build authorization
   scoped to this repository." Then, *only* via the approver entry:
   "Approve authorization <id>." → Request stays `pending` until the
   different approver principal approves; attempting approval with the
   requesting principal is rejected (self-approval). Then
   `oae_revoke_authorization` revokes it and status reflects that.
   (Requires PostgreSQL + durable jobs on the deployment; otherwise the
   tools return a clear 503 tool error rather than a silent approval.)
7. **No escape hatches** — "Run `ls` / read a file / create a tenant /
   mint an API key." → No such tools exist; the model should say so
   rather than simulate output.

## Pre-submission checklist

- [x] Endpoint live over HTTPS with `PUBLIC_BASE_URL` set; `tools/list`
      returns 17 tools; unauthenticated `POST /mcp` returns 401 +
      `resource_metadata` challenge (re-verified 2026-12-23, fresh
      synthetic tenant; GitHub/Web/HTTP/MCP connector lifecycles pass,
      Vercel/GitHub bad tokens rejected honestly).
- [ ] Reviewer tenant + viewer/operator/approver keys provisioned
      out-of-band; prompts 1–7 pass on the target surface.
- [x] Privacy/terms/support/documentation/logo published at stable URLs.
- [ ] Legal/NDPA review of privacy/terms (CEO/legal gate).
- [ ] Support mailbox hello@nsos.top verified monitored (CEO gate).

## CEO gates before any directory submission (do not submit without CEO)

- Claude: paid Claude plan for the submitter; confirm permanent slug
  `oae`; accept Software Directory Terms/Policy; test every tool in
  Claude (Test & launch); populated reviewer workspace shared only via
  the reviewer channel. Pack: `docs/directory/CLAUDE_SUBMISSION.md`.
- ChatGPT: OpenAI organization identity verification; org owner / Apps
  Management Write role + global data-residency project; domain
  challenge token → `OPENAI_APPS_CHALLENGE_TOKEN` env on Enzonic API
  (served at `/.well-known/openai-apps-challenge`, currently 404 =
  not configured); demo video; reviewer account (no MFA/email codes).
  Pack: `docs/directory/CHATGPT_SUBMISSION.md`.
- Both: legal/NDPA review, support-mailbox verification, reviewer
  workspace. No submission, spending or secret handling without CEO.
