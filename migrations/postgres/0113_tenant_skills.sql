-- Governed skill registry installs per workspace (guidance only).
CREATE TABLE IF NOT EXISTS tenant_skills (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, slug TEXT NOT NULL,
    installed_by TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual',
    created_at TEXT NOT NULL, UNIQUE(tenant_id, slug)
);
CREATE INDEX IF NOT EXISTS idx_tenant_skills_tenant ON tenant_skills(tenant_id, created_at DESC);
ALTER TABLE tenant_skills ENABLE ROW LEVEL SECURITY;
ALTER TABLE tenant_skills FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS tenant_skills_isolation ON tenant_skills;
CREATE POLICY tenant_skills_isolation ON tenant_skills
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));
