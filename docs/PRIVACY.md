# OAE privacy policy

> Published at https://oae.nsos.top/privacy. Legal review (incl. NDPA) recommended before directory submission.

Effective date: 18 December 2026 ·
Operator: NSOS Technology, Nigeria ·
Privacy contact: hello@nsos.top

OAE (Open Autonomous Engineer) is a governed engineering control plane.
This policy covers the hosted OAE API and its MCP (Model Context
Protocol) endpoints — the stdio server (`oae-mcp`) and the remote
Streamable HTTP endpoint (`POST /mcp`, production
`https://oae.nsos.top/mcp`). Self-hosted OAE instances are operated by
their own deployers under their own policies.

## What data OAE processes

- **Tenant/workspace data you provide**: tenant name; registered
  repository metadata (provider, `owner/repository`, clone URL, default
  branch, pinned commit/tree SHAs, manifest digests); an optional
  external *credential reference* (e.g. `secret://...`) — never a raw
  repository token. The MCP tools reject raw credentials by design.
- **Mission data**: operation type, mission payloads you submit (for
  example a public GitHub repository URL, review findings, or verify
  checks), mission status, results, and the persisted evidence envelope.
  Payloads are size-capped (64 KiB via MCP).
- **Authorization records**: worker-authorization requests, scope,
  requester/approver principal IDs, decisions, and redacted decision
  reasons.
- **Credentials**: tenant/principal API keys are shown once at issuance
  and stored only as keyed hashes (HMAC-SHA256 with a server pepper;
  legacy keys PBKDF2). OAE cannot recover a lost key. Keys are never
  written to logs by design and are redacted from error messages.
- **Operational data**: request IDs, timestamps, rate-limit counters,
  and error diagnostics needed to run and secure the service.
  hello@nsos.top

OAE MCP tools expose **no shell, filesystem, arbitrary-HTTP,
tenant-creation, or key-minting capability**. An AI client connected over
MCP can only do what the API key it was configured with allows
(viewer = read-only, operator = missions, approver = authorization
decisions), within its own tenant.

## How data is used

- To execute the missions and authorization workflow you request, return
  status/evidence to you (including through the AI client you connected,
  whose own privacy policy then applies to what it receives), enforce
  tenant isolation, roles, rate limits, and audit/governance rules, and
  to secure and debug the service.
- Repository analysis queries GitHub's public API
  (`api.github.com`) with the repository owner/name you submit.
  hello@nsos.top
- Tenant data is not sold and is not used for advertising.
  hello@nsos.top

## Retention and deletion

- Missions, evidence, repository registrations, and authorization
  records are retained for the life of the tenant so evidence remains
  auditable, unless deleted earlier on request.
- Workspace artifacts expire after the configured retention period
  (30 days by default in the reference deployment).
  hello@nsos.top
- API keys can be revoked by the tenant owner at any time; revocation is
  immediate. To delete a tenant and its data, contact
  hello@nsos.top; hello@nsos.top

## Security

Bearer API keys over HTTPS, hashed key storage, tenant-scoped queries,
least-privilege principal roles, separate-principal approval for build
execution (self-approval is rejected server-side), control-plane rate
limits, and no shell/filesystem exposure through MCP. Report
vulnerabilities per [SECURITY.md](../SECURITY.md).

## Your choices

Use least-privilege keys per client (a viewer key for read-only AI
access), keep approver keys out of requesting agents, revoke keys you no
longer use, and do not submit secrets, personal data, or private
repository contents in mission payloads — payloads are persisted as part
of the evidence record. Questions or deletion requests:
hello@nsos.top.
