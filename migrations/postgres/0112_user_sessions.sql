-- Signed-in browser sessions for one-click OAuth consent (no key paste).
CREATE TABLE IF NOT EXISTS user_sessions (
    id TEXT PRIMARY KEY,
    token_hash TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    role TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked_at TEXT,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_sessions_tenant
    ON user_sessions(tenant_id, created_at DESC);

ALTER TABLE tool_connections ADD COLUMN IF NOT EXISTS provider_metadata TEXT NOT NULL DEFAULT '{}';
