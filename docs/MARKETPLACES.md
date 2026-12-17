# OAE Marketplace listing plan — GitHub & Vercel

CEO aim (2026-12-18): public directory listing, plug-and-play discovery.
Nothing submitted yet; no listing/spending without CEO approval.

## GitHub Marketplace
Route: a public **GitHub App** (not OAuth App, not Actions) owned ideally by an
NSOS Technology organization.
Requirements (GitHub docs, checked 2026-12-18):
- Publicly installable, not invite-only/preview; integrates beyond authentication
  (OAE: governed missions/issues/deploy evidence — must be real in the App, not only MCP).
- Accept Marketplace Developer Agreement; org-owned listings submitted by org owner only.
- Listing: publisher contact, relevant description, pricing plan (even free),
  valid privacy policy URL, support link/email, working terms/status links,
  logo + feature card/screenshots, no steering users away from GitHub.
- Handle `marketplace_purchase` webhooks (purchase/cancel/plan change) even for free.
- Paid plans only: verified publisher org (profile/contact, org-wide 2FA, verified
  domain badge), >=100 installations (GitHub App), monthly+annual pricing,
  GitHub retains 5%, payouts monthly after $500 threshold.
Honest gaps: no GitHub App exists yet (only token-based connector + MCP);
no org/publisher verification, privacy/terms final URLs, logo/screenshots,
marketplace webhooks, pricing decision, installs. Free listing first is realistic;
paid is a later gate. Review/onboarding timeline is not guaranteed by GitHub.

## Vercel Marketplace
Routes: **connectable account integration** (OAuth, env/config into projects,
Community badge, installable via site/deploy button) vs **native integration**
(Vercel billing/provisioning, partner program application).
Requirements (Vercel docs/secondary sources, checked 2026-12-18):
- Create Integration form: docs URL, EULA, privacy policy, public support email,
  square logo, 1-8 feature images, redirect/configuration (+optional webhook) URLs,
  accept Integrations Marketplace Agreement, least-privilege scopes.
- Public Marketplace listing for connectable integrations reportedly requires
  >=500 active installations + review-guideline compliance + email review request.
- Native integrations: partner approval checklist, provisioning/billing endpoints,
  OIDC/JWT verification, usage/billing reporting; terms/timeline via Vercel directly.
Honest gaps: OAE has a token-based Vercel connector (this PR), not an OAuth
integration app; no EULA/privacy final, assets, config UI, webhook handler,
installs, or partner application. Realistic path: connectable integration ->
drive installs via OAE docs/deploy button -> request listing at threshold;
native only if billing-through-Vercel becomes strategic.

## Shared prerequisites
Final privacy policy + terms/EULA at stable URLs, support email, logo/screenshots,
demo workspace for reviewers, security/data-handling page, pricing decision by CEO.
