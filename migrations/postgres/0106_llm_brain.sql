-- LLM brain: per-tenant BYOK config (key encrypt-then-MAC, never returned)
-- and usage audit (tokens/model only, no prompt content).
-- Mirrors the idempotent DDL in src/oae/api/llm_brain.py.
CREATE TABLE IF NOT EXISTS llm_brain_configs (
    tenant_id TEXT PRIMARY KEY, provider TEXT NOT NULL, model TEXT NOT NULL,
    base_url TEXT NOT NULL, api_key_encrypted TEXT NOT NULL,
    created_by TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS llm_usage_events (
    seq BIGSERIAL PRIMARY KEY, id TEXT NOT NULL,
    tenant_id TEXT NOT NULL, mission_id TEXT, operation TEXT NOT NULL,
    provider TEXT NOT NULL, model TEXT NOT NULL, brain_mode TEXT NOT NULL,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_tenant ON llm_usage_events(tenant_id, seq DESC);
CREATE INDEX IF NOT EXISTS idx_llm_usage_mission ON llm_usage_events(tenant_id, mission_id);
ALTER TABLE llm_brain_configs ENABLE ROW LEVEL SECURITY;
ALTER TABLE llm_usage_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE llm_brain_configs FORCE ROW LEVEL SECURITY;
ALTER TABLE llm_usage_events FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS llm_brain_configs_tenant_isolation ON llm_brain_configs;
CREATE POLICY llm_brain_configs_tenant_isolation ON llm_brain_configs
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));
DROP POLICY IF EXISTS llm_usage_events_tenant_isolation ON llm_usage_events;
CREATE POLICY llm_usage_events_tenant_isolation ON llm_usage_events
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));
