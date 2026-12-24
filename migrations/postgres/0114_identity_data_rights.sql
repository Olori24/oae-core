-- Magic-link identity claim/recovery (tokens HMAC-hashed, single-use).
CREATE TABLE IF NOT EXISTS workspace_emails (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, email TEXT NOT NULL,
    principal_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'owner',
    verified_at TEXT, created_at TEXT NOT NULL, UNIQUE(tenant_id, email));
CREATE TABLE IF NOT EXISTS magic_link_tokens (
    id TEXT PRIMARY KEY, token_hash TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL, email TEXT NOT NULL,
    principal_id TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'owner',
    expires_at TEXT NOT NULL, used_at TEXT, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS idx_workspace_emails_email ON workspace_emails(email);
CREATE INDEX IF NOT EXISTS idx_magic_link_tenant ON magic_link_tokens(tenant_id, created_at DESC);
ALTER TABLE workspace_emails ENABLE ROW LEVEL SECURITY;
ALTER TABLE workspace_emails FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS workspace_emails_isolation ON workspace_emails;
CREATE POLICY workspace_emails_isolation ON workspace_emails
    USING (tenant_id = current_setting('oae.tenant_id', true)
           OR current_setting('oae.tenant_id', true) IS NULL
           OR current_setting('oae.tenant_id', true) = '')
    WITH CHECK (true);
ALTER TABLE magic_link_tokens ENABLE ROW LEVEL SECURITY;
ALTER TABLE magic_link_tokens FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS magic_link_tokens_isolation ON magic_link_tokens;
CREATE POLICY magic_link_tokens_isolation ON magic_link_tokens
    USING (tenant_id = current_setting('oae.tenant_id', true)
           OR current_setting('oae.tenant_id', true) IS NULL
           OR current_setting('oae.tenant_id', true) = '')
    WITH CHECK (true);
