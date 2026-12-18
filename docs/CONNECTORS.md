# Connected tools — mature connectors

Connect once, OAE works with the tool under governance: reads run
immediately, writes wait for approval, credentials are encrypted and
never returned, every call is audited.

## Catalog
`GET /v1/tool-connections/catalog` — GitHub (Code), Vercel
(Deployment), external MCP servers (AI tools), HTTP/API, Web. Each
entry lists auth methods, scopes in plain language, and its tools.

## One-click sign-in (OAuth)
GitHub and Vercel support one-click OAuth — no token paste — once the
operator registers the OAE OAuth app and sets env vars:

| Provider | Env vars | Redirect URI to register |
|---|---|---|
| GitHub | `GITHUB_OAUTH_CLIENT_ID`, `GITHUB_OAUTH_CLIENT_SECRET` | `https://oae.nsos.top/v1/tool-connections/oauth/github/callback` |
| Vercel | `VERCEL_OAUTH_CLIENT_ID`, `VERCEL_OAUTH_CLIENT_SECRET` | `https://oae.nsos.top/v1/tool-connections/oauth/vercel/callback` |

GitHub: github.com/settings/developers → New OAuth App.
Vercel: vercel.com/dashboard → Integrations → Create (OAuth).

Flow: `POST /v1/tool-connections/oauth/{kind}/start` returns the
provider authorize URL (signed, 10-minute state bound to workspace +
principal); the callback exchanges the code server-side, validates the
account, stores the token encrypted, and redirects back to OAE.
Until env vars are set, the catalog honestly reports one-click as
unavailable and token connect remains the working path.

## Token connect (today, no setup)
GitHub public needs no token; a token unlocks private repos.
Vercel needs an API token (vercel.com/account/tokens). Tokens are
validated against the provider on connect — a bad token is rejected,
never shown as "connected".

## Connection lifecycle
- Status/health, account label, scopes, last tested, last error on
  every connection.
- `POST /v1/tool-connections/{id}/test` — re-validate + rediscover.
- `POST /v1/tool-connections/{id}/disconnect` — clears the stored
  credential, keeps history; reconnect any time.
- `DELETE /v1/tool-connections/{id}` — remove entirely.
