-- Prompt-to-preview missions: prompt -> plan -> approval -> build -> verify
-- -> deploy preview, with a per-mission event timeline and a static preview
-- artifact served by signed URL. Mirrors the idempotent DDL in
-- src/oae/api/prompt_missions.py so API-first and migration-first deploys
-- converge on the same schema.
CREATE TABLE IF NOT EXISTS prompt_missions (
    id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, prompt TEXT NOT NULL,
    name TEXT NOT NULL, status TEXT NOT NULL, stages JSONB NOT NULL,
    brief JSONB NOT NULL, plan JSONB NOT NULL, evidence JSONB NOT NULL,
    workspace_id TEXT, created_by TEXT NOT NULL, approved_by TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, id)
);

CREATE TABLE IF NOT EXISTS prompt_mission_events (
    seq BIGSERIAL PRIMARY KEY,
    id TEXT NOT NULL, tenant_id TEXT NOT NULL, mission_id TEXT NOT NULL,
    event_type TEXT NOT NULL, stage TEXT, message TEXT NOT NULL,
    data JSONB NOT NULL, created_at TEXT NOT NULL,
    UNIQUE (tenant_id, id),
    FOREIGN KEY (tenant_id, mission_id)
        REFERENCES prompt_missions (tenant_id, id) ON DELETE CASCADE
);

-- Preview artifacts are served by signed URL without a tenant session, so
-- this table intentionally has no RLS policy; the app only serves a row
-- whose status is 'deployed' and whose HMAC token verifies.
CREATE TABLE IF NOT EXISTS prompt_preview_artifacts (
    mission_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL,
    html TEXT NOT NULL, sha256 TEXT NOT NULL, status TEXT NOT NULL,
    created_at TEXT NOT NULL, deployed_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_prompt_missions_tenant_created
    ON prompt_missions(tenant_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_prompt_mission_events_mission_seq
    ON prompt_mission_events(tenant_id, mission_id, seq);

ALTER TABLE prompt_missions ENABLE ROW LEVEL SECURITY;
ALTER TABLE prompt_mission_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE prompt_missions FORCE ROW LEVEL SECURITY;
ALTER TABLE prompt_mission_events FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS prompt_missions_tenant_isolation ON prompt_missions;
CREATE POLICY prompt_missions_tenant_isolation ON prompt_missions
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));

DROP POLICY IF EXISTS prompt_mission_events_tenant_isolation ON prompt_mission_events;
CREATE POLICY prompt_mission_events_tenant_isolation ON prompt_mission_events
    USING (tenant_id = current_setting('oae.tenant_id', true))
    WITH CHECK (tenant_id = current_setting('oae.tenant_id', true));
