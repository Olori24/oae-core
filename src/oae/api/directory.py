"""Public directory pages + connected-client self-serve revocation.

Stable URLs for Claude/ChatGPT directory listings:
  /privacy /terms /support /documentation /logo.svg
  /.well-known/openai-apps-challenge (env OPENAI_APPS_CHALLENGE_TOKEN)
Authenticated:
  GET    /v1/oauth/clients          list clients granted to this tenant
  DELETE /v1/oauth/clients/{id}     revoke all tokens for that client+tenant
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response

from oae.api.auth import TenantPrincipal, require_principal
from oae.api.db import db

router = APIRouter(tags=["directory"])

SUPPORT_EMAIL = "hello@nsos.top"
# Cloudflare email-obfuscation markers: keep the support address readable
# in raw HTML for directory reviewers and validators.
_EMAIL_LINK = (
    f'<!--email_off--><a href="mailto:{SUPPORT_EMAIL}">{SUPPORT_EMAIL}</a><!--/email_off-->'
)
EFFECTIVE = "18 December 2026"

_LOGO = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" rx="112" fill="#070b09"/><rect x="125" y="125" width="262" height="262" rx="83" fill="none" stroke="#63e6b1" stroke-width="18"/><circle cx="256" cy="256" r="112" fill="none" stroke="#63e6b1" stroke-width="18"/><path d="M192 315 324 187" stroke="#63e6b1" stroke-width="18" stroke-linecap="round"/><circle cx="338" cy="176" r="18" fill="#63e6b1"/></svg>"""


def _page(title: str, body: str) -> HTMLResponse:
    html = f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title} — OAE</title><link rel="icon" href="/logo.svg">
<style>body{{font-family:system-ui,sans-serif;background:#f5efe0;color:#0b2e24;margin:0}}
main{{max-width:760px;margin:0 auto;padding:40px 20px 64px;line-height:1.65}}
h1{{font-size:2rem}}a{{color:#0b6b4f}}footer{{margin-top:48px;font-size:.9rem;opacity:.75}}
.card{{background:#fff;border:1px solid #e2d9c3;border-radius:16px;padding:20px}}table{{border-collapse:collapse;width:100%;font-size:.92rem}}th,td{{border:1px solid #e2d9c3;padding:8px 10px;text-align:left;vertical-align:top}}code{{word-break:break-word}}</style></head>
<body><main><p><a href="/">← OAE</a></p><h1>{title}</h1>{body}
<footer>OAE (Open Autonomous Engineer) by NSOS Technology · <a href="/privacy">Privacy</a> ·
<a href="/terms">Terms</a> · <a href="/support">Support</a> · <a href="/documentation">Documentation</a></footer>
</main></body></html>"""
    return HTMLResponse(html)


@router.get("/logo.svg", include_in_schema=False)
@router.get("/icon.svg", include_in_schema=False)
def logo() -> Response:
    return Response(
        _LOGO, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"}
    )


@router.get("/privacy", include_in_schema=False)
def privacy() -> HTMLResponse:
    return _page(
        "Privacy Policy",
        f"""
<p>Effective {EFFECTIVE}. Operator: NSOS Technology, Nigeria.
Privacy contact: {_EMAIL_LINK}.</p>
<h2>What we process</h2><p>Workspace/tenant name; repository metadata you register
(owner/repository, branch, pinned SHAs); mission payloads, status, results and
evidence; authorization requests and decisions; connected-tool configurations
(credentials encrypted at rest, never returned); OAuth client grants and scopes.
API keys and OAuth tokens are stored only as keyed hashes. Operational logs
(request IDs, timestamps, errors) for security and debugging.</p>
<p>Hosted apps you build with OAE can receive customer submissions (orders and
bookings). Those submissions include the customer's name and phone number, the
items or service requested, the total, and an optional scheduled date. They are
stored for the app owner's workspace, shown only to that owner in OAE, and are
never sold or used for advertising. If you operate a hosted app, tell your
customers their name and phone number are collected to fulfil their order or
booking.</p>
<p>Prompts, chat messages, product briefs and mission evidence you submit are
processed to run OAE. If you connect your own LLM provider key (for example an
OpenAI-, Anthropic- or Groq-compatible endpoint you configure), the relevant
prompt, brief, chat and evidence text is sent to that LLM provider for
processing under that provider's terms and privacy policy; your provider key
is encrypted at rest and never returned. With no LLM provider connected, OAE
uses its built-in heuristic mode and sends no prompt text to an LLM provider.</p>
<h2>How we use it</h2><p>To run the missions and approvals you request, enforce
tenant isolation, roles, scopes, rate limits and audit, and secure the service.
Repository analysis may query GitHub's public API with the repository you submit.
Connected tools receive only the arguments of calls you approve. AI clients you
connect (e.g. Claude, ChatGPT) receive tool results under their own policies.
Customer names and phone numbers from hosted-app submissions are used only to
show the order or booking to the app owner and let the owner fulfil it.</p>
<h2>What we never do</h2><p>We do not sell tenant data, use it for advertising,
or train models on it. MCP tools expose no shell, filesystem, arbitrary HTTP,
tenant-creation or key-minting capability.</p>
<h2>Retention &amp; deletion</h2><p>Missions, evidence and authorization records are
kept for the life of the workspace for auditability, unless you request deletion.
Workspace artifacts expire after 30 days by default. Revoke any connected client
instantly in OAE (More → Connected clients) or via the API. For workspace
deletion, email {_EMAIL_LINK}; we respond
within 7 days and purge backups within 30 days.</p>
<h2>Security</h2><p>HTTPS, hashed credentials, encrypted connected-tool secrets,
tenant-scoped queries, least-privilege roles/scopes, separate-principal approval
for build execution and write tools, SSRF guards, rate limits, audit events.</p>
<h2>Processors &amp; transfers</h2><p>OAE runs on Enzonic hosting with Cloudflare
in front of the public site (TLS, CDN and abuse protection). Data you direct to
connected tools goes to those providers only for the call you approve — for
example GitHub or Vercel for those connectors, the operator of an external MCP
server or HTTP API you connect, public web pages for web fetch/search, and your
chosen LLM provider if you connect one. Those providers process data under their
own terms, which may involve processing outside Nigeria.</p>
<h2>Cookies &amp; local storage</h2><p>The OAE web workspace stores your workspace
key and UI preferences in your browser's local storage on your device so you can
return to your workspace; treat that device like a password holder and sign out
on shared devices. OAE does not use advertising cookies or sell data.</p>
<h2>Your rights</h2><p>You may ask us to access, correct, export or delete your
workspace data, or to restrict or object to processing, by emailing
{_EMAIL_LINK}. We respond within 7 days. Hosted-app customers should contact the
app owner first for their order/booking details; owners can ask us to delete
submissions for their workspace. If you believe your data was mishandled you may
also complain to the Nigeria Data Protection Commission.</p>
<h2>Your choices</h2><p>Use least-privilege keys per client, keep approver keys
separate, revoke unused clients/keys, and never submit secrets or personal data
in mission payloads. Questions: {_EMAIL_LINK}.</p>""",
    )


@router.get("/terms", include_in_schema=False)
def terms() -> HTMLResponse:
    return _page(
        "Terms of Service",
        f"""
<p>Effective {EFFECTIVE}. OAE is provided by NSOS Technology, Nigeria.
Contact: {_EMAIL_LINK}.</p>
<h2>Service</h2><p>OAE is a governed engineering control plane: missions,
repository analysis, verification, authorization workflows, connected tools and
MCP access for AI clients. Features may change; we aim for honest status and
evidence, never fabricated results.</p>
<h2>Your responsibilities</h2><p>Keep workspace keys secret; use least-privilege
roles; only submit repositories/data you have rights to; review and approve
consequential actions — build execution and connected-tool writes require human
approval by design. Do not submit secrets, unlawful content, or attempt to
bypass tenant isolation, approval gates or rate limits.</p>
<h2>AI clients</h2><p>Connecting Claude, ChatGPT or another MCP client grants it
the scopes you approve, capped by your key role. You can revoke any client at
any time; revocation is immediate. Third-party clients/tools are governed by
their own terms.</p>
<h2>Availability &amp; liability</h2><p>The service is provided as-is without
warranty of uninterrupted availability. To the extent permitted by law, NSOS
Technology is not liable for indirect or consequential loss. Nothing limits
liability that cannot be limited by law.</p>
<h2>Termination</h2><p>You may stop using OAE and request workspace deletion at
any time. We may suspend workspaces that abuse the service or violate these terms.</p>""",
    )


@router.get("/support", include_in_schema=False)
def support() -> HTMLResponse:
    return _page(
        "Support",
        f"""
<div class="card"><p>Email {_EMAIL_LINK}
— we aim to respond within 2 business days. Security reports: same address,
subject “OAE security”.</p></div>
<h2>Connect Claude / ChatGPT</h2><p>Add custom connector/plugin with server URL
<code>https://oae.nsos.top/mcp</code>, approve on the OAE consent screen — one click, no API key or secret to paste. Tools appear in chat after connection.</p>
<h2>Revoke access</h2><p>In OAE: More → Connected clients → Revoke.
Revocation is immediate for that client.</p>
<h2>Connected tools</h2><p>GitHub (one-click sign-in or token; public reads need
no token), Vercel (token connect today — one-click Vercel sign-in is not set up
yet, and the catalog says so honestly), Web fetch &amp; search (read-only),
HTTP/API and external MCP servers. Read tools run straight away; write tools
wait for approval by a different principal. A bad token is rejected on connect
with a plain message — it is never stored as connected.</p>
<h2>Troubleshooting</h2><ul>
<li>Tools not showing in Claude/ChatGPT: disconnect and reconnect the connector,
then tap Connect on the OAE consent screen. No API key or secret to paste: if this device has no workspace yet, OAE creates one for you.</li>
<li>Consent rejected: check the key belongs to the workspace you mean and has
the role the scopes need (viewer = read, operator = missions, approver =
authorization decisions).</li>
<li>A mission looks stuck: open its status/evidence in OAE before retrying;
retry with the same idempotency key so OAE does not queue a duplicate.</li>
<li>Never paste workspace keys, provider tokens or secrets into chat or support
email — support will never ask for them.</li></ul>
<h2>Data requests</h2><p>Access, export or deletion of workspace data: email
{_EMAIL_LINK} from an address you control and name the workspace; we respond
within 7 days (see <a href="/privacy">Privacy</a>).</p>
<h2>Status</h2><p>Service health: <a href="/health">/health</a> ·
Documentation: <a href="/documentation">/documentation</a>.</p>""",
    )


@router.get("/documentation", include_in_schema=False)
def documentation() -> HTMLResponse:
    return _page(
        "Documentation",
        """
<p>OAE — Open Autonomous Engineer. Governed engineering missions for AI-assisted
teams: analyze, review, verify and build with human approval gates and evidence.</p>
<h2>MCP endpoint</h2><p><code>https://oae.nsos.top/mcp</code> (Streamable HTTP,
OAuth 2.0 + PKCE, dynamic client registration). 20 tools: health, identity,
repositories, missions, workspaces, authorizations, connected tools.</p>
<h2>Tools</h2><table><thead><tr><th>Tool</th><th>What it does</th><th>Access</th></tr></thead>
<tbody><tr><td><code>oae_health</code></td><td>Check API/database health</td><td>Read</td></tr><tr><td><code>oae_whoami</code></td><td>Tenant identity for the connected key</td><td>Read</td></tr><tr><td><code>oae_list_repositories</code></td><td>List registered repositories</td><td>Read</td></tr><tr><td><code>oae_register_repository</code></td><td>Register a GitHub repository</td><td>Write</td></tr><tr><td><code>oae_pin_repository_revision</code></td><td>Pin an immutable commit revision</td><td>Write</td></tr><tr><td><code>oae_analyze_repository</code></td><td>Queue read-only analysis of a public GitHub repo</td><td>Write</td></tr><tr><td><code>oae_create_mission</code></td><td>Queue analyze/review/verify/build mission (build needs approved authorization)</td><td>Write</td></tr><tr><td><code>oae_list_missions</code></td><td>List recent missions</td><td>Read</td></tr><tr><td><code>oae_mission_status</code></td><td>Mission status/result, optional bounded wait</td><td>Read</td></tr><tr><td><code>oae_mission_evidence</code></td><td>Recorded evidence envelope for a mission</td><td>Read</td></tr><tr><td><code>oae_list_workspaces</code></td><td>List tenant workspaces</td><td>Read</td></tr><tr><td><code>oae_request_authorization</code></td><td>Request build authorization (different approver decides)</td><td>Write</td></tr><tr><td><code>oae_authorization_status</code></td><td>Authorization status</td><td>Read</td></tr><tr><td><code>oae_approve_authorization</code></td><td>Approve a build authorization (consequential, different principal)</td><td>Write — destructive</td></tr><tr><td><code>oae_revoke_authorization</code></td><td>Revoke a build authorization</td><td>Write — destructive</td></tr><tr><td><code>oae_list_connected_tools</code></td><td>List connected tool sources and their tools (no credentials)</td><td>Read</td></tr><tr><td><code>oae_call_connected_tool</code></td><td>Call a connected tool; writes wait for human approval</td><td>Write — destructive</td></tr><tr><td><code>oae_list_skills</code></td><td>Search bundled skill registry</td><td>Read</td></tr><tr><td><code>oae_install_skill</code></td><td>Install skill guidance for workspace</td><td>Write</td></tr><tr><td><code>oae_recommend_skills</code></td><td>Recommend + auto-install skills for a task</td><td>Write</td></tr></tbody></table>
<h2>Example prompts</h2><ul>
<li>“Use OAE to check health and list my missions.”</li>
<li>“Analyze https://github.com/psf/requests with OAE, then show the evidence.”</li>
<li>“What is the status of my latest OAE mission?”</li>
<li>“List my OAE connected tools.”</li>
<li>“Request OAE build authorization for this workspace.” (A different approver must approve it.)</li>
</ul>
<h2>Consent</h2><p>Connecting Claude, ChatGPT or another MCP client opens the OAE
consent screen: you see the client name and the
scopes it requests, and explicitly approve or deny. Nothing is granted before
you approve. Scopes are capped by your workspace role, and you can revoke
any client instantly in OAE under More → Connected clients; revocation is
immediate. Approving a build authorization and calling connected write tools
are consequential actions: they require approval by a different principal, and
self-approval is rejected.</p>
<h2>Connected tools (inside OAE)</h2><table><thead><tr><th>Connector</th><th>Connect</th><th>Tools</th></tr></thead>
<tbody>
<tr><td>GitHub</td><td>One-click sign-in, token, or public-only with no token</td><td>whoami, list/get repositories, list issues (read); create issue (write, approval)</td></tr>
<tr><td>Vercel</td><td>Token today; one-click sign-in not set up yet (catalog states this)</td><td>whoami, list projects/deployments, get deployment (read); create deployment (write, approval)</td></tr>
<tr><td>Web fetch &amp; search</td><td>Direct</td><td>fetch_url, search_web (read-only)</td></tr>
<tr><td>HTTP / API</td><td>Base URL + optional credential</td><td>request under the base URL; non-GET needs approval</td></tr>
<tr><td>External MCP server</td><td>Streamable HTTP URL + optional credential</td><td>Discovered tools, governed by their read/write hints</td></tr>
</tbody></table>
<p>Every connector supports Connect / Test / Try / Disconnect / Reconnect in
OAE. Disconnecting keeps the configuration so reconnect can re-verify it;
reconnect only reports connected after a live check passes.</p>
<h2>Scopes</h2><p><code>oae:read</code> read tools · <code>oae:write</code>
missions/connected-tool calls · <code>oae:approve</code> authorization decisions.
Scopes are capped by workspace role (viewer/operator/approver/owner).</p>
<h2>Safety model</h2><p>Self-approval is rejected; build missions and connected
write tools require a different approver. No shell/filesystem/arbitrary-HTTP tools.</p>
<p>API reference: <a href="/docs">/docs</a> · <a href="/support">Support</a></p>""",
    )


@router.get("/favicon.ico", include_in_schema=False)
def favicon() -> RedirectResponse:
    return RedirectResponse("/logo.svg", status_code=302)


@router.get("/robots.txt", include_in_schema=False)
def robots() -> PlainTextResponse:
    return PlainTextResponse(
        "User-agent: *\nAllow: /privacy\nAllow: /terms\nAllow: /support\n"
        "Allow: /documentation\nAllow: /\nDisallow: /v1/\nDisallow: /oauth/\nDisallow: /mcp\n"
    )


@router.get("/.well-known/security.txt", include_in_schema=False)
def security_txt() -> PlainTextResponse:
    return PlainTextResponse(
        f"Contact: mailto:{SUPPORT_EMAIL}\n"
        "Preferred-Languages: en\n"
        "Canonical: https://oae.nsos.top/.well-known/security.txt\n"
        "Policy: https://oae.nsos.top/support\n"
        "Expires: 2027-12-23T00:00:00Z\n"
    )


@router.get("/.well-known/openai-apps-challenge", include_in_schema=False)
def openai_challenge() -> PlainTextResponse:
    token = os.getenv("OPENAI_APPS_CHALLENGE_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=404, detail="Not configured")
    return PlainTextResponse(token)


@router.get("/v1/oauth/clients")
def list_connected_clients(
    principal: TenantPrincipal = Depends(require_principal),
) -> dict:
    from oae.api.oauth import ensure_oauth_tables

    ensure_oauth_tables()
    now = datetime.now(timezone.utc).isoformat()
    with db(statement_timeout_ms=10000) as conn:
        rows = conn.execute(
            "SELECT c.id,c.client_name,t.scope,COUNT(*) AS tokens,"
            "MIN(t.created_at) AS first_granted,MAX(t.expires_at) AS latest_expiry "
            "FROM oauth_tokens t JOIN oauth_clients c ON c.id=t.client_id "
            "WHERE t.tenant_id=? AND t.revoked_at IS NULL AND t.expires_at>? "
            "GROUP BY c.id,c.client_name,t.scope ORDER BY first_granted",
            (principal.tenant_id, now),
        ).fetchall()
    return {
        "clients": [
            {
                "client_id": r[0],
                "client_name": r[1],
                "scope": r[2],
                "active_tokens": r[3],
                "first_granted": r[4],
                "latest_expiry": r[5],
            }
            for r in rows
        ]
    }


@router.delete("/v1/oauth/clients/{client_id}")
def revoke_connected_client(
    client_id: str,
    principal: TenantPrincipal = Depends(require_principal),
) -> dict:
    if principal.role not in {"owner", "approver", "operator"}:
        raise HTTPException(status_code=403, detail="Insufficient role to revoke clients")
    from oae.api.oauth import ensure_oauth_tables

    ensure_oauth_tables()
    now = datetime.now(timezone.utc).isoformat()
    with db(statement_timeout_ms=10000) as conn:
        cur = conn.execute(
            "UPDATE oauth_tokens SET revoked_at=? WHERE tenant_id=? AND client_id=? "
            "AND revoked_at IS NULL",
            (now, principal.tenant_id, client_id),
        )
        revoked = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    return {"client_id": client_id, "revoked_tokens": revoked, "revoked": revoked > 0}
