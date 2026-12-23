# Claude Connectors Directory — OAE submission pack (DO NOT SUBMIT without CEO)

Portal: claude.ai/directory/manage → Submit new → MCP connector.
Requires a **paid Claude plan** (Free cannot submit) — CEO decision/spend gate.
Requirements checked 2026-12-18 against Anthropic submission docs.

## Exact fields
- Server URL: `https://oae.nsos.top/mcp`
- Name (≤100): `OAE — Open Autonomous Engineer`
- One-liner (≤200): `Governed engineering missions from Claude: analyze, verify and build with human approval gates and evidence.`
- Description (≤2000): OAE is a governed engineering control plane. From Claude you can check health, list/register repositories, queue analyze/review/verify/build missions, read status and evidence, request build authorization, and call connected tools. Consequential actions are gated: build missions require authorization approved by a different principal (self-approval rejected), connected write tools wait for human approval. No shell, filesystem, arbitrary-HTTP, tenant-creation or key-minting tools. OAuth 2.0 + PKCE with role-capped scopes (oae:read/write/approve); revoke any client instantly in OAE More → Connected clients.
- Categories (1–5): Developer Tools, Productivity, Engineering (pick closest portal options)
- Slug: `oae` (permanent once published — confirm before submit)
- Documentation URL: `https://oae.nsos.top/documentation`
- Privacy policy URL: `https://oae.nsos.top/privacy`
- Support contact: `hello@nsos.top` / `https://oae.nsos.top/support`
- Icon: `https://oae.nsos.top/logo.svg` (also frontend/logo.svg)
- Company: NSOS Technology · https://oae.nsos.top
- Authentication: OAuth 2.0 (dynamic registration, PKCE S256)

## Checklist status
- [x] Remote HTTPS, OAuth works in Claude (connected 2026-12-18, 17 tools, health ok)
- [x] Every tool title + readOnly/destructive/openWorld hints (approve/call_connected destructive; health/whoami/list/status reads openWorld=false)
- [x] Privacy discloses hosted-app customer name/phone submissions and LLM-provider processing of prompts/briefs when a provider key is connected
- [x] Documentation lists all 17 tools, example prompts and the consent/revoke flow (More → Connected clients)
- [x] Docs/privacy/support/icon URLs live (after this PR deploys)
- [ ] Paid Claude plan for submitter (CEO)
- [ ] Test every tool in Claude + confirm in Test & launch step
- [ ] Reviewer test account: create populated synthetic workspace, share key only via reviewer channel
- [ ] Accept Software Directory Terms/Policy (CEO/legal)

## Reviewer demo
1. Add connector `https://oae.nsos.top/mcp`, Connect, tap Connect on consent (one click, no key paste; workspace auto-created if needed).
2. Ask: "Use OAE to check health and list my missions" → oae_health ok, missions listed.
3. Ask: "Analyze https://github.com/psf/requests with OAE" → mission queued; poll status/evidence.
4. Negative: ask to approve your own authorization → rejected (different principal required).
