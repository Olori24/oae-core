-- Connected tools: governed MCP-client + built-in connectors.
-- Mirrors the idempotent DDL in src/oae/api/tool_connections.py.
-- Credentials are stored encrypted (encrypt-then-MAC) and never returned.
CREATE TABLE IF NOT EXISTS tool_connections (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, kind TEXT NOT NULL,
    name TEXT NOT NULL, base_url TEXT, credential_encrypted TEXT,
    status TEXT NOT NULL, tools TEXT NOT NULL DEFAULT '[]',
    created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, id)
);

CREATE TABLE IF NOT EXISTS tool_call_approvals (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, connection_id TEXT NOT NULL,
    tool_name TEXT NOT NULL, arguments TEXT NOT NULL, status TEXT NOT NULL,
    requested_by TEXT NOT NULL, decided_by TEXT,
    self_approved INTEGER NOT NULL DEFAULT 0,
    result TEXT, created_at TEXT NOT NULL, decided_at TEXT,
    UNIQUE (tenant_id, id)
);

CREATE TABLE IF NOT EXISTS tool_connection_events (
    seq BIGSERIAL PRIMARY KEY, id TEXT NOT NULL,
    tenant_id TEXT NOT NULL, connection_id TEXT, event_type TEXT NOT NULL,
    principal_id TEXT, detail TEXT NOT NULL, created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tool_connections_tenant
    ON tool_connections(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_approvals_tenant
    ON tool_call_approvals(tenant_id, status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_tool_events_tenant
    ON tool_connection_events(tenant_id, seq DESC);

ALTER TABLE tool_connections ENABLE ROW LEVEL SECURITY;
ALTER TABLE tool_call_approvals ENABLE ROW LEVEL SECURITY;
ALTER TABLE tool_connection_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE tool_connections FORCE ROW LEVEL SECURITY;
ALTER TABLE tool_call_approvals FORCE ROW LEVEL SECURITY;
ALTER TABLE tool_connection_events FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS tool_connections_tenant_isolation ON tool_connections;
CREATE POLICY tool_connections_tenant_isolation ON tool_connections
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));

DROP POLICY IF EXISTS tool_call_approvals_tenant_isolation ON tool_call_approvals;
CREATE POLICY tool_call_approvals_tenant_isolation ON tool_call_approvals
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));

DROP POLICY IF EXISTS tool_connection_events_tenant_isolation ON tool_connection_events;
CREATE POLICY tool_connection_events_tenant_isolation ON tool_connection_events
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));
