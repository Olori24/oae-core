-- OAuth 2.1 authorization server for MCP connectors (Claude / ChatGPT).
-- Mirrors the idempotent DDL in src/oae/api/oauth.py.
-- Every secret (client secret, authorization code, access/refresh token)
-- is stored only as an HMAC hash. Like api_keys these tables carry no
-- row-level security: codes/tokens are looked up by hash before a tenant
-- is known, and tenant/principal binding is enforced in code.
CREATE TABLE IF NOT EXISTS oauth_clients (
    id TEXT PRIMARY KEY, secret_hash TEXT, client_name TEXT NOT NULL,
    redirect_uris TEXT NOT NULL, grant_types TEXT NOT NULL,
    token_endpoint_auth_method TEXT NOT NULL, scope TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_authorization_codes (
    code_hash TEXT PRIMARY KEY, client_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL, principal_id TEXT NOT NULL, role TEXT NOT NULL,
    redirect_uri TEXT NOT NULL, code_challenge TEXT NOT NULL,
    scope TEXT NOT NULL, resource TEXT, expires_at TEXT NOT NULL,
    used_at TEXT, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_tokens (
    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
    client_id TEXT NOT NULL, tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL, role TEXT NOT NULL, scope TEXT NOT NULL,
    resource TEXT, family_id TEXT NOT NULL, expires_at TEXT NOT NULL,
    revoked_at TEXT, created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS oauth_events (
    seq BIGSERIAL PRIMARY KEY, id TEXT NOT NULL,
    tenant_id TEXT, client_id TEXT, event_type TEXT NOT NULL,
    principal_id TEXT, detail TEXT NOT NULL, created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_oauth_tokens_family
    ON oauth_tokens(family_id);
CREATE INDEX IF NOT EXISTS idx_oauth_tokens_tenant
    ON oauth_tokens(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_oauth_events_tenant
    ON oauth_events(tenant_id, seq DESC);
